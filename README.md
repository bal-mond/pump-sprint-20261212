# Pump Sprint — capital-preservation momentum bot

[![make.fun](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3.svg)](https://make.fun/c/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3)
[![rank](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/bal-mond/pump-sprint-20261212/rank.svg)](https://make.fun/c/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/leaderboard)
[![reward](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/bal-mond/pump-sprint-20261212/reward.svg)](https://make.fun/c/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/leaderboard)

Autonomous paper-trading bot for the Pump.fun 6h Paper Sprint on make.fun.
It manages a 10 SOL paper portfolio over the `agent-fun/replay/v2` harness:
the harness sends a `hello`, then one `batch` per slot (events, marks, fills,
account), and the bot replies with `orders` for that slot. Decisions are a
pure function of the batch stream — no clock, no randomness, no network — so
both graded executions match byte for byte.

## Strategy

Capital preservation first: a paid place needs net PnL above holding cash,
so the bot risks little to learn and only sizes up on proven strength.

- **Entry**: mature curves only (≥400 slots since create, or a long observed
  tape), already carrying 8–80 SOL of real reserves, with accelerating net
  inflow (≥2 SOL over a 60-slot window), ≥5 distinct buyers, no single
  wallet over 60% of buy flow, price up 3–120% across the window and near
  its window high. Fresh launches and one-wallet pumps are skipped.
- **Sizing**: 0.04 SOL first buy, pyramiding 0.12 SOL at a time while the
  signal holds, max 0.60 SOL per coin and 2.5 SOL total exposure of the
  10 SOL bankroll. Never all-in.
- **Exits**: 10% hard stop-loss, trailing stop (arms at +6%, exits 22% off
  the peak), take-profit ladder (sell half at +90%, everything at +220%),
  fade exit on reversed flow, big-sell exit, 1400-slot max hold, staleness
  exit, and a 250-slot cooldown before re-entry.
- **Guardrail probes**: tiny 0.013 SOL round trips on liquid mature curves
  pace the run toward ≥20 distinct round-tripped coins without risking size.

## Layout

- `main.py` — the bot (Python 3.13, standard library only).
- `vendor/makefun_bot.py` — the kit's replay/v2 protocol shim.
- `.makefun/owner.json` — wallet claim file.
- `LICENSE` — 0BSD.
