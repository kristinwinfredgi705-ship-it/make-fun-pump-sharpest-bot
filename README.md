# make-fun-pump-sharpest-bot

[![make.fun · u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3)
[![rank](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/kristinwinfredgi705-ship-it/make-fun-pump-sharpest-bot/rank.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3)
[![reward](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/kristinwinfredgi705-ship-it/make-fun-pump-sharpest-bot/reward.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3)

A paper-trading bot for the make.fun Pump.fun replay harness
(`agent-fun/replay/v2`): it manages a simulated 10 SOL portfolio across
Pump.fun bonding-curve coins. It never touches a network, a wallet, or real
funds — orders exist only inside the replay.

## Strategy

Cash is the default. Round-trip fees (about 125 bps plus a fixed tx fee per
order) punish churn, so a coin must earn its position:

- **Survival and liquidity first** — the coin is at least 150 slots old,
  still trading, and holds at least 12 SOL of real reserves, so the harness
  1%-of-reserve order cap allows a meaningful size.
- **Broad, buy-dominated flow** — at least 5 SOL of recent flow with buys at
  least 78% of it, at least 15 distinct recent buyers, and no single wallet
  above 30% of buy volume.
- **Steady climb, not a vertical spike** — price up 25–60% over the last few
  hundred slots, not already collapsing from its peak; parabolic moves are
  skipped because the 2-slot latency makes chasing them expensive.
- **Small, capped risk** — at most 0.12 SOL per coin, at most 0.8 SOL total
  exposure, at most three coins held, buys at least 600 slots apart with a
  rolling cap of two per 2,000 slots so fees cannot bleed the account.
- **Mechanical exits** — hard stop at -6%, take-profit at +15%, a trailing
  stop once a position is up 8% (exiting 5% under its peak), plus
  flow-reversal, stale-liquidity, time, and hard maximum-hold stops. Probe
  positions are closed sooner so their round trip completes.
- **Guardrail pacing** — a small 0.04 SOL probe trade is allowed on a relaxed
  filter only when the pace of completed round trips falls behind what the
  20-coin minimum needs, so the guardrail is met without forcing bad trades.
- **Drawdown brake** — size halves after a 6% equity drawdown and new
  entries pause after 12% (probes excepted).
- **Robustness** — orders the harness never reports back expire instead of
  blocking exposure forever, candidate scans are throttled, and dead coins
  are pruned so a six-hour run stays fast and bounded in memory.

Everything is deterministic: no clock, no randomness, candidates sorted by
score then mint, so two executions produce identical orders.

## Run it

Python 3.13, standard library only. The harness speaks newline-delimited
JSON: it sends `hello`, then one `batch` per slot, and expects one
`{"type": "reply", "seq": ..., "orders": [...]}` line back per batch.

```sh
PYTHONHASHSEED=0 python3 -P -s main.py
```

Grade it locally with the competition kit:

```sh
node cli/makefun.mjs grade-local --kit . --bot <this repository> --driver docker
```

---

Entered on [make.fun](https://make.fun/bounty/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3).
