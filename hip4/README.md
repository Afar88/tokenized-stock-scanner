# HIP-4 paper market-maker

A **paper** market-maker for Hyperliquid HIP-4 outcome (prediction) markets. Stdlib Python only.
It reads Hyperliquid's public info API (`https://api.hyperliquid.xyz/info`), public earnings data
and, optionally, news headlines. No wallet, signing or real orders. Every quote and fill is pretend.

It follows the rules from the research study (28 Dec 2026): no riskless arbitrage exists on HIP-4
(YES and NO share one merged book), so the only plausible strategy is quoting price-threshold
markets around a model fair value. With $30 spread over up to 3 markets in $3 quotes the expected result is cents, so this exists to
measure, on paper, whether quoting survives adverse selection.

## Files

| File | What it is |
|---|---|
| `mm_core.py` | Pure logic and the config (`DEFAULT_CONFIG`): fair value, quote width, selection, fill rule, quote persistence (`reconcile`), expiry cutoffs, inventory, settlement, drawdown |
| `paper_mm.py` | One run: reads live data, checks fills, settles, re-quotes, writes the ledger and reports |
| `data_branch.sh` | Restore / save the `hip4-data` orphan branch (one parentless snapshot commit per run) |
| `market_rules.py` | Market-type trading rules: US hours + NYSE calendar, earnings blackout, macro-release table, shock breaker |
| `headline_tripwire.py` | Keyless RSS feeds, Gemini classification and temporary pauses on opening quotes |
| `grading.py` | Self-grading (markouts, calibration) and gated, bounded auto-tuning; the "Self-grading" report section |
| `daemon.py` | Nonstop mode for a server: websocket feed, reprice on book/perp moves, live-print fills, reports + push every 10 min (see "Run on a server") |
| `wsclient.py` | Minimal stdlib websocket client used by the daemon |
| `deploy/hip4-daemon.service`, `deploy/install.sh`, `deploy/fetch_secrets.sh` | systemd unit, installer and SSM secret fetcher for the daemon (Ubuntu 24.04) |
| `tests/` | Offline tests with fake market data, RSS and Gemini responses, and mocked websocket messages |
| `../.github/workflows/hip4-paper.yml` | Offline PR tests and paper runs dispatched by an outside cron-job.org timer every ~10 minutes |

## Rules (all in `DEFAULT_CONFIG`, override with `--config my.json`)

- **Capital** $30 paper, up to 8 markets at once (`max_markets`), one bot state per market. Opening quotes aim at
  $3 each (`open_target_usd`, `ceil(3 / price)` whole shares; down to the $1 buy minimum when the budget is short).
  At most 2 resting orders per market, $5 cap per market (cost basis + new buying order, `max_exposure_usd`) and
  $30 across all markets (cost basis of every position + every resting buying order, `max_total_exposure_usd`, and
  never more than paper cash). Markets are filled in ranking order, so a squeezed budget shrinks the last one.
- **Order minimums** (`min_order_usd` = 1 for buys, `sell_min_usd` = 0 for closing sells): checked 29 Dec 2026 from
  `historicalOrders` of 70 active outcome traders on the public info API. Buy orders on outcome coins were accepted
  from $1 notional (thousands of $1-2 buys, about 1,570 filled; no buys under $1 of any status). Sells of held
  shares were accepted far below $1 (e.g. 1 share at 14.4c). **The $0 sell minimum is inferred from that order
  history, not documented by Hyperliquid**; set `sell_min_usd` in a config file if that changes.
- **Markets:** daily crypto price binaries (protocol "Recurring" SOL, then ETH, then BTC; deployer crypto binaries
  that expire within 36h come after the Recurring one of the same coin), then single-price stock/index binaries on
  `xyz:` perps by volume. Mid 12-88c, at least 6h to expiry (fox VWAP dailies: `min_hours_to_expiry_fox`, 4h in the
  batch run, 1h in the daemon), at least $200 24h volume (YES + NO coin). Fox markets never get opening quotes in
  their last `fox_no_open_min` (60) minutes.
  Skipped: touch, averaged-price (VWAP / `fox` venue), sports, range/scalar, external-feed, Fed and fallback legs.
  Held markets are worked first (and always, even past `max_markets`), then the top-ranked others.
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
  ask = fair + w, never crossing the book and never more than 0.1c better than the best price.
- **Resting quotes persist across runs:** each run works out the quotes it wants, then keeps a paper order already
  resting if its side and purpose are unchanged and its price is within 0.5c (`requote_tolerance`) of the new
  price. A kept order keeps its id, its original placement time and its remaining size (a partly filled closing
  order keeps resting for the rest). A closing order is kept only while its remaining size equals the whole position,
  an opening order only while it is at most one share bigger than what we would post now. Everything else is
  cancelled and re-placed.
- **After a fill:** only the reducing side, a closing sell of the whole position at any size (the $0 sell minimum),
  posted in the same run that sees the fill. Nothing gets stuck under a minimum any more, so the old top-up rescue
  (`allow_topup`, `topup_max_exposure_usd`) is off by default and only matters with a `sell_min_usd` above 0.
  History: on 29 Dec 2026 02:23 UTC partial fills left 19 NO @ 54.3c on #91871 under the then-assumed $10
  minimum; with the old $10 rules (kept as regression tests) a top-up unstuck it, with the new rules it just sells.
- **Expiry:** stop quoting 60 min before daily expiry, 2h before multi-day stock markets, and before the 16:00
  New York close on the expiry day. Inventory left then is held to settlement.
- **Drawdown:** equity $6 (20%) below its peak pauses quoting for 24h (inventory still settles).
- **Fees:** opening free; reducing pays 0.04% maker, settlement pays 0.07% on the payout; times
  `max(1, 2 x deployerFeeScale)` read from live `outcomeMeta` (protocol daily markets 1x, deployer markets 2x).
- **Paper fills:** a resting quote fills only on a public `recentTrades` print that happened after the quote was
  first placed and went **through** its price (strictly below our bid / above our ask). A touch never fills.
  Each print fills at most half its size, rounded down to whole shares, at our price. The last print time and
  trade ids seen per coin are kept in the ledger (`state.trades_seen`), so no print is counted twice.
- **Settlement:** after expiry, from the HL perp 1m candle that opens at the expiry minute (proxy for the
  06:00 UTC mark of daily markets and the 90s trade price of deployer markets). YES pays 1 if price >= strike.
- **Stale guard:** if a market's book is older than 2 minutes, or its perp mark is missing, that market's quotes
  are cancelled for the run; the run is `STALE` when no market could be worked.

## Market-type trading rules (`market_rules.py`)

Each rule blocks **opening quotes and top-ups only**; a held position always keeps its closing quote, whose
price the exit guard below limits during these windows. A blocked flat
market is skipped and counted under its skip reason (`US hours: ...`, `earnings: ...`, `macro: release window`,
`shock breaker: ...`, `calendar: ...`); a blocked held market is noted as "closing quotes only". `rules_enabled`
turns them all off; every window below is a config key.

- **US hours** (stock/index markets, every `xyz:*` underlying, `us_hours_classes`): opening quotes only 09:30-16:00
  America/New_York on NYSE trading days (built-in 2026-2027 holiday and 13:00 early-close table, DST via zoneinfo),
  +0.5c half-width in the first 30 min after the open (`us_open_extra_width`, `us_open_extra_width_min`). A year
  outside the table blocks (`calendar_out_of_range_blocks`).
- **Earnings** (single stocks only; indexes, ETFs, commodities, FX and pre-IPO names are exempt): no opening quotes
  from 48h before to 24h after the report (`earnings_pre_hours`, `earnings_post_hours`; an estimated date is widened
  by `earnings_date_slack_days`). Dates from the keyless Robinhood earnings endpoint and CNBC quote events, the same
  sources and window logic as the retired stock bot (`risk_rules.py` before PR #6); cached in the ledger for 12h.
  An unknown date (both sources failed, or no upcoming report listed) blocks (`earnings_unknown_blocks`).
- **Scheduled macro releases** (crypto and index markets, `macro_classes`): no opening quotes from 30 min before to
  30 min after (`macro_pause_before_min` / `_after_min`) each release in the dated table (`macro_event_kinds`):
  FOMC decisions and FOMC minutes at 14:00 ET; CPI, NFP, PPI, PCE (Personal Income and Outlays), GDP advance and
  Retail Sales at 08:30 ET. Single stocks are covered by US hours and earnings. No live fetch at run time. Sources
  (fetched 2026-12-29):
  - FOMC: https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm (2027 minutes dates are decision + 21 days,
    per that page's "released three weeks after the date of the policy decision")
  - CPI: https://www.bls.gov/schedule/news_release/cpi.htm
  - NFP (Employment Situation): https://www.bls.gov/schedule/news_release/empsit.htm
  - PPI: https://www.bls.gov/schedule/news_release/ppi.htm
  - PCE and GDP advance: https://www.bea.gov/news/schedule/next-year
  - Retail Sales: https://www.census.gov/retail/release_schedule.html
  - NYSE holidays / early closes: https://www.nyse.com/markets/hours-calendars
- **Shock breaker** (every market): if the underlying perp moved more than 1.0% (crypto) / 0.6% (stock/index)
  within the last 10 min of 1m candles (high/low vs the first open), or the outcome book's spread is more than 2x the
  median of our snapshots of it over the last 2h (at least 3), opening quotes on that market stop for 30 min
  (`shock_*` keys). Logged as a `shock_breaker` event; active pauses are listed on the report's "Trading rules" line.

## Exit guard (closing quotes)

The rules above only block **opening** quotes, so before 29 Dec 2026 a closing quote chased fair value. Post-mortem
#91871 (XYZ100 >= 27911): we held 25 NO @ 58c; at the 14:30 UTC US open the index spiked through the strike and
YES went 37c -> 52c. Each run re-priced the closing bid to fair - width (30.6c, 37.8c, 32.8c, 43.9c), and run 100
(14:43 UTC) posted 51.3c. It rested 10 minutes, the index fell back, prints hit 41-42c and the stale bid filled at
51.3c (realized -$2.32). The exit guard (`paper_mm.exit_guard`, `mm_core.guard_exit_price`) now limits closing quotes:

- **No chasing in volatile windows:** during the first 30 min of the US session (stock/index markets,
  `us_open_extra_width_min`), an active shock-breaker pause, a macro-release pause or a headline pause on that
  market, a closing quote may not get more aggressive than the previous run's closing quote on that market (a
  closing bid cannot go up, a closing ask cannot go down). Holding the price or backing off is fine. With no previous
  closing quote, it is posted `exit_guard_extra_width` (2c) wider than normal.
- **Step limit, always:** a closing quote moves at most `exit_max_step_c` (3, in cents) more aggressive per run
  than the previous closing price on that market. Moving less aggressive is unlimited.
- A closing quote always exists (the guard only changes its price, never removes it). Under
  `exit_guard_expiry_min` (30) minutes to expiry the guard is off.
- The previous price is kept per held market in `state.exit_last` (the price that actually rested, kept or newly
  placed) and dropped when the position goes flat or flips side; it survives stale or paused runs. A ledger from
  before the guard falls back to the closing order that rested in the run just before.
- Every guarded quote is an `exit_guard` event (`action` held / step / wider, `wanted_px`, `px`, `prev_px`,
  `windows`) and an "Exit guard" line in `reports/latest.md`, e.g. `#91871 exit guard: held bid at 32.8c (wanted
  51.3c; US open first 30 min)`. `exit_guard_enabled: false` turns it off (the report then says OFF).

Replay of runs 96-100 with the logged fair values and books (`tests/test_exit_guard.py`), starting from run 95's
28.0c bid: 30.6c, 33.6c (step-limited from 37.8c), 32.8c, 32.8c (held from 43.9c), **32.8c at run 100 instead
of 51.3c**, so the 41-42c prints would not have filled it. With the US-open window off, the step limit alone gives
35.8c and 38.8c at runs 99-100.

## Inventory skew (added 2026-12-29)

While a market is held, both quotes lean toward offloading the position (`inventory_skew_enabled`, default on):

- `skew = inventory_skew_k (0.5) x (position cost / max_exposure_usd) x half-width`, capped at one half-width.
  Holding YES moves the quote centre **down** (lower bid and lower ask, so the closing ask is cheaper); holding NO
  moves it **up**. Flat markets get no skew. Example: $2.50 cost of the $5 cap at a 2c half-width -> 0.5c.
- The skew is applied before the exit guard, so the guard keeps the final say: no more aggressive closing quote in
  the US-open, shock, macro or headline windows, and at most 3c more aggressive per `exit_step_interval_sec`. The
  usual book rules still hold (never cross, at most 0.1c inside the best price), so a closing quote already resting
  at the touch does not move further. There is no fee-adjusted price floor on closing quotes in this bot, so there
  is none for the skew to respect (closing below cost is allowed, as before).
- Logged in `marks.skew`, `run_markets.skew` and the "Inventory skew" column of the market table in
  `reports/latest.md` (e.g. `-0.80c (holding YES)`).

## Trend-tilt A/B test (added 2026-12-29)

Markets are split into **group A (control)** and **group B (tilt)** by the parity of SHA-256(`trend_ab_salt`:outcome
id), so a market keeps its group across runs and restarts (`mm_core.ab_group`; changing the salt reshuffles).

- Group B: the momentum signal is the underlying perp's return over the last `trend_window_min` (30) minutes
  (current mid vs the open of the 1m candle at now - 30 min). S is moved by `trend_beta` (0.5) x that return
  (half the recent move continues) and fair is re-priced; the change in fair is capped at `trend_tilt_cap` (3c).
  The band moves with it; the half-width is unchanged. Group A gets no tilt. No candle -> no tilt.
- `trend_tilt_enabled: false` turns the tilt off (groups are still recorded).
- Recorded per mark (`marks.fair_raw` = model fair before the tilt, `fair` = after, `trend_ret`, `tilt`,
  `ab_group`), per fill (`fills.ab_group`), per calibration row (`calibration.ab_group`, from the scored snapshot)
  and per worked market (`run_markets.ab_group`, `tilt`; "Trend A/B" column in `reports/latest.md`).
- The self-grading section adds an **A vs B** table: fills (shares), share-weighted +30m markout, settled markets,
  model and book Brier. Fills and markets from before the test have no group and are left out.
- Width and vol-blend tuning gates stay per market type and ignore the group.

## Headline tripwire

Set `GEMINI_API_KEY` as a GitHub Actions repository secret (or in the environment for a local run).
Use a [free-tier Gemini API project](https://ai.google.dev/gemini-api/docs/pricing#gemini-3.5-flash-lite).
Without a key the guard quietly skips all network calls. Never put a key in the JSON config.

Each scan (every run, or every 5-min selection tick under the daemon) checks resting markets and markets about
to get a quote. Feeds, current news only:

- **Google News RSS** search per asset: `https://news.google.com/rss/search?q=("<Name>" OR "<TICKER>") when:1h&hl=en-US&gl=US&ceid=US:en`
  (`"<TICKER>" when:1h` for unmapped assets). `when:1h` limits it to the last hour.
- **[CoinDesk RSS](https://www.coindesk.com/arc/outboundfeeds/rss/)** for crypto underlyings.

Items are sorted newest first by RSS `pubDate` (Google News RSS has no sort parameter, so the bot sorts). Only titles
that name the asset count. A title is sent to Gemini only if its `pubDate` is at most `headline_max_age_min` (45) old;
older ones and items **without a parseable `pubDate`** are recorded once as checked and can never start a pause. The bot
sends the public title and asset, not article bodies, positions or orders, to `gemini-3.5-flash-lite` for a structured
JSON judgment.

The prompt asks only for fresh, discrete, surprising events likely to move the asset more than ~1% within the next hour
and not already priced in: hacks, outages or halts at major venues, regulatory or court actions, ETF approvals or
denials, major company news for that stock (earnings surprise, guidance, M&A, CEO exit), macro surprises, war or
sanctions. Price-move recaps ("Bitcoin drops below $48,000"), technical analysis, opinion and predictions, miner/whale
flow commentary, minor or regional exchange news and old news are explicitly not market moving. Each verdict also
carries `is_recap_or_commentary`; a pause needs `market_moving: true`, `is_recap_or_commentary: false` and confidence
at or above `headline_min_confidence`.

| `--config` key | Default | Effect |
|---|---:|---|
| `headline_tripwire_enabled` | `true` | Independent of `rules_enabled`; set to `false` to bypass the guard |
| `headline_min_confidence` | `0.85` | Minimum confidence for a flag |
| `headline_max_age_min` | `45` | Ignore titles whose RSS `pubDate` is older than this |
| `headline_pause_min` | `60` | Pause length, from detection, not publication |
| `headline_cap_min` | `180` | At most one headline pause per underlying per this window (measured from the last pause start) ... |
| `headline_override_confidence` | `0.95` | ... unless a new flag reaches this confidence (it then starts a fresh pause) |
| `headline_max_calls` | `16` | Total Gemini attempts per run, shared across assets, newest titles first |

SQLite records links in `headline_seen` when submitted or skipped as stale/undated, even on a failed call. For a title
naming multiple candidate or resting assets, one call requests an array of separate verdicts, one per matching ticker.
Duplicates never restart a pause. Unsent fresh items can be considered next run while still fresh. Pauses persist in
`state` by underlying (`headline_pause:<underlying>`, last start in `headline_last_pause:<underlying>`) so another
strike on the same asset cannot bypass one. A pause cancels resting openings and blocks new openings and top-ups,
**not closing quotes**.

`headline_pause` is written to `events.jsonl` **once, when a pause starts** (underlying, title, link, `published`,
reason, confidence, UTC deadline, `override`), not on every tick. While a pause lasts, the `headline tripwire` skip and
the note in `reports/latest.md` carry the title, reason and deadline. The report also has one line:
`Headlines: N checked, M flagged, pauses active: BTC until 20:10 UTC` (N new matching titles this scan, M verdicts
that passed the rules, with flags held back by the cap noted in brackets).

RSS and Gemini requests time out after 10 seconds. An unavailable feed is skipped; invalid JSON, rate
limits and other Gemini errors stop further classification for that run. `headline_error` records the
source and error type, not the request or response. The paper run continues; existing pauses still expire
on their original deadlines. A per-run cap does not guarantee daily free quota.

## Self-grading and auto-tuning (`grading.py`)

Runs at the end of every run (an error there is logged as `grading_error` and never stops the run).

- **Markouts:** every fill gets a `fill_grades` row and four `markouts` rows: +10 / +30 / +60 min after the print
  that filled us, and at settlement. A timed horizon takes the book mid (and model fair) from the closest run
  snapshot (`marks`) within 5 / 10 / 15 min (`markout_tolerance_min`), else the outcome coin's closest 1m candle
  with a trade (a traded price, labelled as such), else it is `missing`. A horizon after expiry uses the settlement
  value. Markout = signed PnL per share vs our fill price from our side: bid `ref - px`, ask `px - ref`.
- **Calibration:** for every market we priced that has settled (settle value from our own settlement, else the same
  1m-candle rule), our last pre-expiry fair, the book mid in that snapshot and the outcome (1/0) go to `calibration`
  with Brier score and log loss for model vs book, plus the realized-only and book-implied-only fairs.
- **Auto-tuning** (`learning_enabled`, default on, per market type: crypto daily, crypto binary, stock/index binary):
  - width multiplier (start 1.0, range 0.8-2.0, at most 0.1 per UTC day) once >= 30 fills have a 30-min markout:
    +0.1 when the share-weighted average 30-min markout is below -0.5c, -0.1 when above +1c;
  - realized/book vol blend weight (start 0.5, range 0.3-0.7, at most 0.05 per UTC day) once >= 20 settled markets:
    toward whichever single-source fair had the lower Brier (by more than 0.002).
  Every change goes to `tuning_changes`, `events.jsonl` (`tuning_change`) and the reports with its reason. With
  `learning_enabled` false the run uses x1.0 and the configured vol weight. All thresholds are `learn_*` config keys.

## Outfox ("fox") VWAP binaries and the competition filter (added 2026-12-29)

**What they are.** Venue `fox` lists `template:binaryPrice` markets such as #91880
`perp:BTC|priceDescription:1s VWAP (size weighted; carry; 1d) https://outfox.trade/explorer/?perp=BTC|seconds:60|threshold:48600|time:20261229-2100`
(a second wording, `trade-second-vwap-v2 price grid`, is the same thing). The template settles on the `seconds`-second
average of the named price ending at `time`; for these the price is Outfox's 1-second, size-weighted VWAP of the
**Hyperliquid perp's own trades** (carried forward through seconds with no trade). Daily rounds expire 21:00 UTC; BTC,
ETH and HYPE are listed (HYPE was added to `crypto_priority`). Fox also lists 5m/15m/1h rounds and xyz:* (CL, ANT) rounds:
the 6h-to-expiry rule and the same-day stock rule keep those out.

**Outfox price data.** No keyless Outfox API was usable: `outfox.trade`, `outfox.trade/explorer/` and `outfox.trade/api/`
answer **HTTP 451 "not available in your region"** to the sandbox and would to US-hosted GitHub runners
(`api.outfox.trade` does not resolve). Since the index is built from HL perp trades, the bot uses the **HL perp mid as a
proxy** for the reference price and records, each run, the gap between that mid and the size-weighted VWAP of the perp's
last public prints inside the 60 s window (`recentTrades`, ~10 prints, so it is a spot check). Reports and the `marks`
table (`ref_source`, `ref_gap`) say **proxy**. Third-party pages that describe these rounds: usehyperodds.com/deployers/outfox,
hip4markets.com/predictions/91880.

**Fair value.** The existing driftless lognormal model with S = the proxy reference. The settlement average over the last
A = 60 s cuts the variance: for a Brownian path with tau to expiry, Var(average) = (tau - A) + A/3 = **tau - 2A/3**
(and tau^3 / (3A^2) once inside the window), so `T_eff = averaged_T(T, 60)` replaces T in the fair, the band and the
peer implied vol (`marks.T_eff`). A Monte Carlo test checks the formula. At hours to expiry the change is ~40 s of
variance, i.e. tiny.

**Fees.** `fee_mult = max(1, 2 x deployerFeeScale)` as before. Fox publishes **no** `deployerFeeScale`; a third-party venue
without one is charged `third_party_fee_mult_default` = **2x** on closing and settlement fees (conservative; Outfox
advertises a 0% deployer fee, which would be 1x).

**Settlement.** 1) `settledOutcome.settleFraction` from the public info API (the deployer-signed on-chain result; pruned after
a while); 2) otherwise a **proxy**: the typical price (o+h+l+c)/4 of the HL perp 1m candle ending at expiry vs the strike,
after a 5 min wait. The settlement `source` says which one.

**Self-grading.** Fox markets are their own market type, **crypto daily (fox VWAP)** (`crypto_fox_vwap`): own markouts,
calibration rows and tuning gates.

**Competition filter** (`comp_*` keys; port of the 2026-12-29 competition study). For each not-held market that passes the
other filters (at most `comp_max_markets` = 30 per run), the run reads `recentTrades` for the YES and NO coins and keeps the
prints of the last 6h. Maker = the non-aggressor in `users` (buying NO = selling YES). It **skips** a market when the book
spread is **under 2c**, or when **2 or more** distinct addresses are known multi-market bots (`comp_bots`, 14 addresses)
or two-sided makers. Survivors are ranked by the study's score
`min(spread_c, 15) x min(1, vol24/200)^0.5 x min(1, takers/3) / (1 + two_sided + bots + 0.5 x repeat_two_sided)`,
highest first (old SOL > ETH > BTC > stocks order breaks ties). Held markets are never filtered. The report has a
"Competition filter" table. `recentTrades` returns only ~10 prints per coin, so on a busy market the window is shorter
than 6h. Extra exclusions: `exclude_underlyings` (list) and `exclude_same_day_stock` (xyz:* strikes within 24h are never
opened). Sports, touch, range/scalar and external-feed markets stay excluded by type.

## Output (branch `hip4-data`)

- `hip4_paper.sqlite`: `runs`, `run_markets` (one row per market worked per run), `orders` (`kept_runs` counts the
  runs an order was kept), `fills`, `positions`, `settlements`, `marks`, `skips`, `markets`, `headline_seen`, `state`. Older ledgers
  are migrated in place on open (new columns and tables added, nothing reset; `state.schema_version` = 5; v5 adds `fills.ab_group`, `calibration.ab_group`, `marks.fair_raw/trend_ret/tilt/ab_group/skew` and `run_markets.skew/ab_group/tilt`). Grading
  tables: `fill_grades`, `markouts`, `market_outcomes`, `calibration`, `tuning_changes`; `state.learning` holds the
  learned parameters.
- `events.jsonl`: one line per quote, fill, settlement, cancel, pause, run summary and error
- `reports/latest.md`: the last run: a per-market table (state, fair, book, quotes new/kept, position, cost basis,
  buying cash reserved, inventory skew, trend A/B group and tilt), the model per market, inventory, equity, PnL, why markets were skipped
- `reports/YYYY-MM-DD.md`: day summary (runs, quotes, fills, fees, PnL, equity, "what we'd have earned"),
  trades, and one row per run (a run with several markets lists them in the Market / Fair / Quote / Book cells in
  the same order, joined by " / "; `runs.market` is the first market, `runs.market_name` lists all of them)

## Run

```
python3 -m unittest discover -s hip4/tests -v
python3 hip4/paper_mm.py --data-dir /tmp/hip4-data     # one paper run against live public data
```

GitHub: Actions -> **HIP-4 paper market-maker** -> Run workflow, or
`POST /repos/Afar88/tokenized-stock-scanner/actions/workflows/hip4-paper.yml/dispatches` with `{"ref":"main"}`.
Pull requests run only offline tests, without secrets. A manual run on a feature branch uses that
branch's code and a copy of the current ledger. Only dispatches on `main` save back to `hip4-data`.

## Run on a server (nonstop daemon)

`hip4/daemon.py` runs the same paper logic continuously (it calls `paper_mm.run()`, so fills, settlement, grading,
every guard and the ledger schema are the batch run's). Python 3 standard library only; no paid services.

- **Data:** one websocket to `wss://api.hyperliquid.xyz/ws`: `l2Book` + `trades` for each worked outcome (YES and NO
  coin; held, resting and selected markets) and `l2Book` for their underlying perps (plus perp `trades` for fox VWAP
  markets). Everything else (outcomeMeta, candles, settlement, books of markets we do not stream) is REST, cached and
  kept under a self-imposed 800 weight/min.
- **Repricing:** a light tick runs when a worked YES book's top changes, its perp mid moves by
  `daemon_perp_move_bps` (2 bp), or a print arrives on it, at most once every `daemon_reprice_throttle_sec` (2 s)
  per market. Light ticks keep the last selection (`only`), skip the competition filter, grading and headline scan, and
  are **rolled back** unless something happened (fill, settlement, new/cancelled quote, pause, new equity peak), so
  the ledger and the daily report only grow with real activity.
- **Fills:** judged on every public print since the subscription (the subscription starts with the last 30 prints),
  not REST's last 10, with the same rule (through our price, after placement, half the print's size, each print once).
- **Every 5 min** (`daemon_select_every_sec`): full market selection with the competition filter, headline scan,
  self-grading, settlement; always saved. **Every 10 min** (`daemon_report_every_sec`): also `reports/latest.md` and
  the daily report, then a push of ledger + events + reports to `hip4-data` with `data_branch.sh` when `GITHUB_TOKEN`
  is set (no token: skipped and logged; the token is passed to git as an http header and never printed).
- **Daemon-mode config** (`daemon.DAEMON_DEFAULTS`, override in a JSON file via `HIP4_CONFIG`): `min_hours_to_expiry_fox`
  1.0 (others stay 6h); the exit guard's 3c step is measured from an anchor refreshed at most every
  `exit_step_interval_sec` (600 s), so a closing quote moves at most 3c more aggressive per 10 min, not per tick.
  Under 30 min to expiry the exit guard is off as before, and the daily cutoff still stops all quotes 60 min before expiry.
- **Expired markets leave the websocket.** The moment a watched market passes its expiry (checked on every loop
  pass, not only at the 5-min selection) its YES/NO coins (and its perp, unless another live market uses it) are
  unsubscribed and never resubscribed, also after a reconnect; a held position stays tracked for settlement over REST,
  and its `l2Book` is no longer re-read (Hyperliquid answers HTTP 500 after expiry and closes a socket that streams it).
- **Websocket flapping.** A connection that closes within 60 s is a flap. From the 3rd flap in a row the reconnect
  delay backs off 1, 2, 4 ... capped at 30 s, and the manager probes: one 3 s window with no subscriptions (a close
  then blames nothing), then the subscriptions in batches 3 s apart, bisecting any batch followed by a close; a
  single subscription that closes the socket is quarantined for 30 min and logged (`websocket quarantined ...`).
  Tunable with `daemon_ws_*` in `DAEMON_DEFAULTS`.
- **Health:** one log line a minute (websocket state, `quarantined=N`, `expired=N`, ticks, saves, errors, markets,
  quotes, equity, REST calls, last push). `SIGTERM`/`SIGINT` finish the current tick, close the websocket, try a last push and exit 0.

Install (EC2 Ubuntu 24.04, repo cloned at `/opt/hip4`):

```
sudo -u ubuntu git -C /opt/hip4 pull && sudo bash /opt/hip4/hip4/deploy/install.sh
journalctl -u hip4-daemon -f
```

`install.sh` creates `/opt/hip4/.venv` if needed, creates `/etc/hip4.env` (mode 600, non-secret settings) from a
template if missing, restores the latest ledger + reports from the public `hip4-data` branch into `/var/lib/hip4`
(skipped when a ledger is already there; `--force-restore` replaces it), installs the AWS CLI if missing (snap
`aws-cli`, else apt `awscli`), installs a root-owned copy of `fetch_secrets.sh` at `/usr/local/lib/hip4/`, installs
`hip4-daemon.service` (`Restart=always`, user `ubuntu`) and enables and starts it.
Update: `sudo -u ubuntu git -C /opt/hip4 pull && sudo bash /opt/hip4/hip4/deploy/install.sh` (or just `sudo systemctl restart hip4-daemon`
when only Python files changed).
Pull as `ubuntu` (the repo owner), never with plain `sudo git pull`: root-owned files in `.git` break the daemon's
own pushes to `hip4-data`. If an earlier root pull already happened, run `sudo chown -R ubuntu:ubuntu /opt/hip4` once.
One-off check without the websocket: `HIP4_DATA_DIR=$HOME/hip4-check /opt/hip4/.venv/bin/python hip4/daemon.py --once`
(paths come from the environment: `HIP4_DATA_DIR`, `HIP4_CONFIG`, `HIP4_REPO_DIR`; they must sit under /var/lib, /opt, /srv, /home, /etc or the repo).

**Secrets (AWS SSM Parameter Store).** Nothing secret is typed on the server or kept in git. Two optional
SecureString parameters in `eu-north-1`:

| Parameter | Becomes | Enables |
|---|---|---|
| `/hip4/github_token` | `GITHUB_TOKEN` | push of ledger + reports to `hip4-data` (fine-grained token, Contents read/write on this repo only) |
| `/hip4/gemini_api_key` | `GEMINI_API_KEY` | the headline tripwire |

Before every start, systemd runs `fetch_secrets.sh` as root (`ExecStartPre=+`); it reads each parameter with the
instance's IAM role (`ssm:GetParameter` on `arn:aws:ssm:eu-north-1:716997671778:parameter/hip4/*` plus `kms:Decrypt`)
and writes `/run/hip4/secrets.env` (mode 600, owner `ubuntu`). The unit reads `EnvironmentFile=/etc/hip4.env` and then
`EnvironmentFile=-/run/hip4/secrets.env`; systemd reads them in that order and the later file wins, so an SSM value
overrides an empty `GEMINI_API_KEY=` in `/etc/hip4.env`. A parameter that does not exist is left out; a failed AWS call
keeps the value from the previous `secrets.env` when there is one (it survives restarts, not a stop), otherwise leaves
it out. Either way the script logs a warning and exits 0, so the daemon always starts (push or headlines just stay
off). Values are never printed.

Add or rotate a secret from any machine with AWS credentials for account 716997671778 (or AWS CloudShell in
eu-north-1), typing the value at a hidden prompt so it stays out of shell history:

```
read -rs V && aws ssm put-parameter --region eu-north-1 --name /hip4/github_token --type SecureString --overwrite --value "$V"; unset V
read -rs V && aws ssm put-parameter --region eu-north-1 --name /hip4/gemini_api_key --type SecureString --overwrite --value "$V"; unset V
```

(or AWS console -> Systems Manager -> Parameter Store -> Create / Edit, type SecureString). Remove one with
`aws ssm delete-parameter --region eu-north-1 --name /hip4/gemini_api_key`. Then on the server:

```
sudo bash /opt/hip4/hip4/deploy/install.sh --refresh-secrets      # restart; prints the fetch_secrets lines
journalctl -u hip4-daemon -b --no-pager -o cat | grep -E "fetch_secrets:|hip4 daemon starting" | tail -4
```

The start-up line ends with `push on|off (no GITHUB_TOKEN), headline on|off (no GEMINI_API_KEY)`. Secrets only
change on a restart. `GITHUB_TOKEN=` / `GEMINI_API_KEY=` in `/etc/hip4.env` still work as a fallback without SSM,
but an SSM value always wins.

**Handover (only one writer).** While the daemon owns the ledger, the GitHub Actions batch run must not write
`hip4-data`. Set the repository variable `HIP4_BATCH_DISABLED=true` (Settings -> Secrets and variables -> Actions ->
Variables): the workflow's `paper` job is then skipped (a `batch-disabled` job logs why), and `paper_mm.py` itself
exits without writing when that env (or config `batch_disabled`) is set. Order: set the variable, then run
`install.sh --force-restore` so the daemon starts from the last batch ledger, then add `/hip4/github_token` in SSM and `--refresh-secrets`. Pausing the
cron-job.org timer is optional once the variable is set. To go back, delete the variable (and stop the daemon or
remove its token). If both write anyway, `data_branch.sh` never overwrites the other's newer data: a conflicting save
keeps the branch as it is and retries next time.

## Caveats

- Daemon: a quote cancelled in a reprice can miss a print that happened just before the cancel but arrived over the
  websocket after it (milliseconds); fills during a restart gap are only seen if they are in the 30-print snapshot.
  The daily report gets one row per saved tick (every 5 min plus every quote change), so it is longer than with the
  10-min batch. `events.jsonl` grows on the server and is pushed whole.
- `recentTrades` returns only the latest prints. If more trades happened since our quote than it returns,
  older ones are missed (logged as `trade_window_truncated`), which can only under-count fills.
- Paper fills ignore queue position and assume a quote rested between runs; a real bot
  re-quotes in seconds and faces faster adverse selection.
- Settlement uses the 1m candle open (a trade price), not the exact interpolated mark or 90s window.
- The $1 buy minimum and the missing sell minimum come from other traders' order history (29 Dec 2026), not from
  Hyperliquid's docs, which give no outcome order-size rule.
- A kept paper order is assumed to keep resting for as long as the bot keeps it; fills still need a print through
  our price, so queue position is ignored either way.
- The macro and NYSE tables end with 2027; update `market_rules.py` before then (outside them, the rules block).
  The earnings sources are unofficial keyless endpoints; non-US tickers usually come back unknown and stay blocked.
- Self-grading: several fills from one print are graded separately (correlated); snapshots are only every ~10 min,
  so a +10 min markout can be up to 5 min off target; the candle fallback is a trade price, not a mid.
- Outcome markets also have an unpublished "Excluded Persons" list in the Hyperliquid terms. Paper only.
