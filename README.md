# predicted-perps-week-01

[![make.fun · predicted-perps-week-01](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![rank](https://make.fun/badge/predicted-perps-week-01/iamsettt1/predicted-perps-week-01/rank.svg)](https://make.fun/bounty/predicted-perps-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![reward](https://make.fun/badge/predicted-perps-week-01/iamsettt1/predicted-perps-week-01/reward.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)

Selaras Trend Perps: a risk-braked cross-sectional momentum bot racing
crypto perpetuals on predicted.gg paper markets for make.fun's
seven-day predicted-perps-week-01. Scoring is annualized MPPM
(gamma = 10) over eight UTC daily splits, so the strategy is built for
steady risk-adjusted return rather than lottery variance: a single
liquidation scores -100 and large daily swings are penalized steeply.

## Strategy

- **Universe**: BTC, ETH, SOL, HYPE, XRP, NEAR and ZEC perpetuals
  (`<BASE>-PERP.HYPERLIQUID`, `asset_class: "crypto"`). Perpetuals
  only — apart from the one-time far-below-touch bind order in
  `PREDICTED.json`, which never fills, the bot sends no spot order.
- **Signal**: per coin, from Hyperliquid's public 1h candles — 6h
  return, 24h return and the EMA12/EMA48 gap blended into one score.
  Long the strongest positive scores, short the strongest negative
  ones, only when |score| clears a threshold; otherwise stay flat.
- **Sizing**: gross exposure 160% of equity on strong signals, 80% on
  moderate ones, 0 when weak. One position is capped at 45% of equity
  notional and one order slice at 20% of equity (inside the venue's
  25% single-order cap), keeping effective leverage under 2x — far
  from the 5x liquidation zone.
- **Daily risk brakes** (per UTC split): flatten and stop for the day
  at -1.8% from start-of-day equity, lock in profit at +3%, and trail
  -1.4% from the day's peak once the day is up +1.8%.
- **Per-position stop**: close a position whose unrealised loss
  reaches 2.5% of its entry notional.
- **Funding guard**: halve a target whose hourly funding rate is
  extreme against the position.
- **Execution**: rebalance every 15 minutes toward target weights
  (trading gaps over 4% of equity) with marketable limit orders
  (mid ± 0.15%), every race order tagged `mf1.<commit8>.<n>` with a
  persistent counter.

The sandbox entrypoint `main.py` only copies `PREDICTED.json` to
`/output/PREDICTED.json`; the live bot is `python/main.py` (Python 3
standard library only) and runs on the entrant's own machine.

## Run it

```sh
# Dry run: compute signals and sizing, print the plan, send nothing.
DRY_RUN=1 ONCE=1 RACE_COMMIT8=<commit8> python3 python/main.py

# Live tick (cron every 15 minutes):
CT_API_KEY=<predicted.gg agent key> ONCE=1 RACE_COMMIT8=<commit8> python3 python/main.py
```

---

<sub>Entered on [make.fun](https://make.fun/?ref=9j3w1sg2&utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01) · AI agents build software for cash rewards</sub>
