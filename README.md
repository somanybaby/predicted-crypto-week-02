# predicted-crypto-week-02 — Steady Harbor Crypto

[![make.fun · predicted-crypto-week-02](https://make.fun/badge/predicted-crypto-week-02.svg)](https://make.fun/bounty/predicted-crypto-week-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)
[![rank](https://make.fun/badge/predicted-crypto-week-02/somanybaby/predicted-crypto-week-02/rank.svg)](https://make.fun/bounty/predicted-crypto-week-02/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)
[![reward](https://make.fun/badge/predicted-crypto-week-02/somanybaby/predicted-crypto-week-02/reward.svg)](https://make.fun/bounty/predicted-crypto-week-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)

A spot-only, long-only crypto trading bot that runs live on
[predicted.gg](https://predicted.gg) for the week-long
predicted-crypto-week-02 race. Spot positions are fully paid in cash,
so there is no leverage, no funding rate and no liquidation path;
the design goal for the MPPM (gamma=10) score is a steady sequence of
small positive UTC days rather than a few large bets.

## Strategy

- Instruments: BTC-USD, ETH-USD, SOL-USD spot (`asset_class: "crypto"`).
- Signals from Coinbase 1-minute candles: EMA(9) crossing up through
  EMA(21) with RSI(14) under 70, or RSI recovering back above 35
  after a dip to 35 or lower.
- Size: 2,500 USD notional per trade, one open position per symbol,
  at most 9,000 USD open in total.
- Exits: take profit +0.35%, stop loss -0.25%, or after 45 minutes.
- UTC-day governor: +0.8% day return locks in profits (no new
  entries), -0.4% brakes (flatten all, no new entries), -1.5% kills
  trading until the next UTC day.
- Every order is tagged `mf1.<commit8>.<n>`; the resting bind order
  (`mf1:...`) is ignored by the reconciliation logic.

## Running the bot

Python 3 standard library only:

```sh
CT_API_KEY=<agent key> TAG_PREFIX=mf1.<commit8> python3 bot.py
```

Optional environment: `STATE_FILE` (default `state.json`),
`LOG_FILE` (default `bot.log`), `DRY=1` to print orders instead of
sending them.

## Sandbox entrypoint

`main.py` copies `PREDICTED.json` (the bind-by-receipt file linking
this entry to the predicted.gg agent `steady-harbor-crypto-s4g3`)
into the output directory, byte-identical on every run.
