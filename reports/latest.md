# Paper trading: latest run

- **Run:** 2026-12-28 22:52 UTC (workflow_dispatch), status **OK**, scan took 33s
- **Mode:** paper only (dry run), strategy **maker** (limit orders on the HL perp around fair value, token hedge once filled). Live trading is disabled.
- **Routes quoted:** 53 of 53 eligible; executable 53, non-executable 0, HL book failures 0, fallbacks used 0
- **Best executable entry net:** +0.036% on AMZNc (base) vs xyz:AMZN via kyberswap (total edge +0.020%); maker mode takes liquidity only above its take threshold (see Maker book)
- **Market regime:** after_hours
- **Session:** trade.xyz session `extended_overnight`
- **Risk rules (routes blocked, any reason):** EX_DIVIDEND 2; awaiting 2nd-run confirmation: 0
- **Share multipliers:** 63/74 read; unknown (entry blocked): AAPLon, CRCLon, GOOGLon, INTCon, METAon, MRVLon, MSFTon, MUon, NVDAon, PLTRon, SLVon
- **Entries opened this run:** 0; positions closed this run: 0
- **Open positions:** 0; unrealized PnL $+0.00; realized PnL $+0.00 over 0 closed trades (win rate 0.0%, liquidations 0)
- **Idle reserve:** $5,000.00; funding accrued on closed trades $+0.00

## Maker book

- **Total:** short PnL $+0.00, token PnL $+0.00, fees $-0.00, gas $-0.00, funding $+0.00, realized **$+0.00**; open inventory $+0.00 (at fair and the latest token quote, before exit costs); **net $+0.00**; APR on capital **n/a (under 1h of history)**
- **Round trips:** 0 (avg net n/a); asks filled 0/0, closing bids filled 0/0, taker entries 0
- **Adverse selection** (fair at hedge vs our ask, + = price kept rising): n/a; **hedge lag** (token price paid vs when the ask was posted): n/a
- **Capital:** $7,500 (max notional + short margin); open 0 ($0 notional), 0.01 days since the first maker run
- **This run:** quoting off (extended_overnight); offset 0.2%; delta $+0.00; filled none; hedged none; closed none; taken none
- Paper fills: a quote fills only if HL 1m candles traded through it by a tick before the next run; the token hedge is priced at the next run's executable quote. A real maker bot re-quotes within seconds.

## Top executable routes (by entry net)

| Route | Multiplier | Buy px / share | HL short VWAP | Entry net | Funding APR (7d, conservative) | Total edge | Gate |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | :--- |
| AMZNc (base) vs xyz:AMZN via kyberswap | 1.00000 | $273.9059 | $274.0300 | +0.036% | +5.37% | +0.020% | pass |
| NVDAx (solana) vs xyz:NVDA via jupiter_lite | 1.00282 | $141.4528 | $141.5100 | +0.030% | +5.47% | +0.015% | pass |
| MSFTc (base) vs xyz:MSFT via kyberswap | 1.00139 | $464.2296 | $464.3300 | +0.012% | +3.37% | -0.020% | pass |
| MUc (base) vs xyz:MU via kyberswap | 1.00010 | $744.4359 | $744.5400 | +0.004% | +4.75% | -0.017% | EX_DIVIDEND |
| NVDAc (base) vs xyz:NVDA via kyberswap | 1.00125 | $141.4950 | $141.5100 | +0.000% | +5.47% | -0.016% | pass |

Per-run history for the day is in `reports/YYYY-MM-DD.md` (UTC). Not financial advice.
