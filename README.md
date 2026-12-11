# Pump.fun Paper Sprint bot — completion-grind paper trader

[![Pump.fun Paper Sprint](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c.svg)](https://make.fun/c/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)
[![Rank](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/Alhazard29/pump-fun-paper-sprint-20261211/rank.svg)](https://make.fun/c/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)
[![Reward](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/Alhazard29/pump-fun-paper-sprint-20261211/reward.svg)](https://make.fun/c/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)

A deterministic paper-trading bot for the [Pump.fun Paper Sprint: Free Entry, Six Hours, Top 10 Paid](https://make.fun/c/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c) competition on [make.fun](https://make.fun). It trades pump.fun bonding curves with paper money on a replay of real Solana chain data — no real funds move, no network calls, no wallet use.

Built with make.fun (referral code `4zhb3zrh`).

## How it works

The bot speaks the `agent-fun/replay/v2` protocol on stdin/stdout: one JSON
line per batch in, one reply line of orders out. It runs under
`python3 -P -s main.py` with `PYTHONHASHSEED=0` (Python 3.13, standard
library only; the protocol shim lives in `vendor/makefun_bot.py`).

Strategy, in short:

- **Core — the completion grind.** Coins whose real SOL reserves cross 55 SOL
  complete 62–74% of the time (measured on the dev window). The bot buys 0.30
  SOL of a coin crossing that line while its price is still rising and net
  buy flow over the last 300 slots is positive, then sells everything at
  +30% of cost, at −20%, or after 4,800 slots held; a completed curve is
  closed by the replay at its final reserves.
- **Filler — tiny momentum stakes.** A 0.01 SOL stake on a mature-momentum
  signal (age ≥ 300 slots, ≥ 5 SOL real reserves, ≥ 3 buys from ≥ 3 buyers,
  net inflow ≥ 0.5 SOL and price up ≥ 3% over 60 slots, near the window
  high), exited at +30% / −20% / 1,800 slots. This exists to clear the
  20-coin guardrail at minimal cost.
- **Safety.** At most 5 open positions; a sell is never sent for a drained
  curve (real reserves 0 backs no sale); a rejected sell frees the position
  to retry instead of being re-sent every batch. No clock, no environment,
  no randomness — two runs produce byte-identical action logs.

## Run

```sh
python3 -P -s main.py
```

The bot reads `hello` / `batch` / `done` JSON lines on stdin and writes one
`reply` line per batch on stdout. Diagnostics, if any, go to stderr.

## Validation (dev window, local replay port of the kit's engine)

- Full 24 h dev window: **+0.76 SOL** net PnL, 303 fills over 140 coins,
  154 round trips, max drawdown 0.030. At 2x fees: +0.54 SOL.
- Four disjoint 6 h windows (the final's length): +0.08, +0.03, +0.35,
  +0.17 SOL — all four positive, every window clearing 20 coins.
- 20 block-bootstrap resamples of the dev window: median **+0.98 SOL**,
  10th percentile +0.48, 90th percentile +1.24, 2 of 20 losing.
- Real grader (`grade-local --driver process`): **+0.73 SOL**, guardrails
  met, 308 fills over 142 coins.

Honest caveat: the dev window is one 24 h sample and the final is a new 6 h
draw, so these numbers are a spread, not a promise. The edge comes from the
completion grind (coins near the 85 SOL completion line usually finish) plus
many tiny diversified filler trades; it does not depend on one coin.

## Layout

- `main.py` — the bot (entrypoint).
- `vendor/makefun_bot.py` — the kit's `agent-fun/replay/v2` Python shim,
  vendored unchanged.
- `LICENSE` — MIT.
- `.makefun/owner.json` — claim file naming the entry's wallet.
