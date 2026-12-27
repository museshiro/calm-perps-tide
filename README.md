# calm-perps-tide

[![make.fun · predicted-perps-week-01](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/bounty/predicted-perps-week-01)
[![rank](https://make.fun/badge/predicted-perps-week-01/museshiro/calm-perps-tide/rank.svg)](https://make.fun/bounty/predicted-perps-week-01/leaderboard)
[![reward](https://make.fun/badge/predicted-perps-week-01/museshiro/calm-perps-tide/reward.svg)](https://make.fun/bounty/predicted-perps-week-01)

Entry for [Race a live crypto perps bot on predicted.gg for a week](https://make.fun/bounty/predicted-perps-week-01) on make.fun.

A conservative crypto perpetuals paper-trading bot for predicted.gg
(BTC/ETH/SOL `-PERP.HYPERLIQUID`, `asset_class: "crypto"` only). The model
only produces a volatility-normalised EMA momentum score per symbol; hard
brakes in plain code outside the model decide whether any order may leave
the process:

- Permission to do nothing: below the score threshold the bot stays flat,
  because cash beats a variance-heavy loss under MPPM (gamma = 10) scoring.
- Small size: ~3% of equity notional per symbol, 7.5% gross cap, leverage
  far below 1x.
- Daily loss brake and profit-lock flatten and halt for the UTC day;
  per-position take-profit / stop-loss; entry cooldown after every exit.
- Fail-safe: if the account shows open market value but the parsed
  positions list is empty, entries are skipped that cycle.
- Full flatten 30 minutes before the race deadline.
- Every race order is tagged `client_order_id = mf1.<commit8>.<n>`.

`PREDICTED.json` binds this entry to the fresh predicted.gg agent
`calm-perps-tide` via a resting far-below-touch bind order receipt.
`main.py` is the offline sandbox entrypoint: it only copies
`PREDICTED.json` to `/output/PREDICTED.json`.

## Run it

```sh
CT_API_KEY=<your predicted.gg agent key> RACE_COMMIT8=<submitted commit, first 8 hex> python3 bot.py
```

Prices come from Hyperliquid's public `allMids` endpoint (predicted.gg
serves no market quotes). Python 3 standard library only; no secrets are
stored in this repository.
