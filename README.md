# HIP-4 paper market-maker

A **paper** market-maker for Hyperliquid HIP-4 outcome (prediction) markets, in stdlib Python.
It reads Hyperliquid's public info API and nothing else: **no keys, no wallet, no signing, no real orders, no posts.**
Every quote and fill is pretend. Not financial advice.

> **Stock bot retired (2026-12-28).** This repo used to hold a tokenized-stock arbitrage / basis scanner and its
> paper-trading bot. It was retired on 2026-12-28. Its code is still in the git history (any commit before the
> retirement PR) and its last ledger and reports remain on the `paper-data` branch. The permanent log of its runs is
> archived in [tokenized-stock-paper-log](https://github.com/Afar88/tokenized-stock-paper-log).

## What it does

- $30 pretend capital over up to 3 markets at once: opening quotes of about $3 each (whole shares, $1 buy minimum),
  at most 2 resting orders and $10 per market, $30 in total. Closing sells of held shares can be any size (inferred
  from order history, a config flag). Resting quotes persist across runs while their price stays within 0.5c.
- Picks daily crypto price binaries first (SOL, then ETH, then BTC), then single-price stock/index binaries on
  Hyperliquid `xyz:` perps. Mid 12-88c, at least 6h to expiry, at least $500 24h volume. Skips touch, averaged-price,
  sports and range markets.
- Fair value: driftless lognormal from the Hyperliquid perp, with vol = 50% 7-day realized + 50% book-implied
  (stocks at least 1.3x realized). Skips a market if the model and the book mid differ by more than 5c.
- Quotes fair ± max(1.5c, 0.4 x book spread, half the model band), never crossing the book. After a fill, quotes only
  the reducing side. Stops quoting 60 min before daily expiry, 2h before multi-day stock markets, and before the US
  close on the last day. Pauses 24h after a $6 (20%) drawdown. Cancels a market's quotes if its data is older than 2 minutes.
- Paper fills are conservative: a quote fills only when a public trade after its placement goes through its price (each trade counted once), for at most
  half that trade's size. Positions settle at expiry from the perp price.

Full rules, output format and caveats: **[hip4/README.md](hip4/README.md)**. All parameters are in
`DEFAULT_CONFIG` in [`hip4/mm_core.py`](hip4/mm_core.py) and can be overridden with `--config my.json`.

## How it runs

- [`.github/workflows/hip4-paper.yml`](.github/workflows/hip4-paper.yml) runs the offline tests, then one paper run.
  It has no schedule: an outside cron-job.org timer calls it with `workflow_dispatch` every ~10 minutes.
- The ledger (`hip4_paper.sqlite`), `events.jsonl`, `reports/latest.md` and one `reports/YYYY-MM-DD.md` per day live on
  the orphan branch **`hip4-data`** (one snapshot commit per run).
- [tokenized-stock-paper-log](https://github.com/Afar88/tokenized-stock-paper-log) copies `hip4-data` every hour into its
  `hip4/` folder, keeps every report row, and shows a "HIP-4 market maker (paper)" section in its SUMMARY.md.

## Run it yourself

```
python3 -m unittest discover -s hip4/tests -v
python3 hip4/paper_mm.py --data-dir /tmp/hip4-data        # one paper run against live public data
```

Or: Actions -> **HIP-4 paper market-maker** -> Run workflow (branch `main`).

## Run on a server

`hip4/daemon.py` runs the same paper bot nonstop (websocket feed, reprices within seconds, fills from every live
print). On an Ubuntu server with the repo at `/opt/hip4`:

```
sudo -u ubuntu git -C /opt/hip4 pull && sudo bash /opt/hip4/hip4/deploy/install.sh
journalctl -u hip4-daemon -f
```

Details, the `GITHUB_TOKEN` push and the `HIP4_BATCH_DISABLED` handover: [hip4/README.md](hip4/README.md#run-on-a-server-nonstop-daemon).

## Caveats

The research behind this found no riskless arbitrage on HIP-4 and expects cents, not dollars, from quoting with $30.
Paper fills ignore queue position and assume each quote rested between runs; a real bot faces faster adverse
selection. Hyperliquid's terms also have an unpublished "Excluded Persons" list for outcome markets. Paper only.
