# Zero-Slippage Momentum Sleeves

[![make.fun · u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/Fawulana/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123-entry/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/Fawulana/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123-entry/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)

Deterministic paper-trading bot for the make.fun Pump.fun 6H Paper Sprint
(agent-fun/replay/v2), in a single standalone Python file (`main.py`, stdlib
only, no vendored SDK). Competition:
https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123

## Strategy

Every buy is sent with 0 bps max slippage, so it fills only if the price did
not rise during the 2-slot latency — a filter against chasing a spike that
already happened. Two sleeves share that entry discipline:

- **Sleeve A (conviction momentum):** price up at least 80% over the last 250
  slots with buy-dominated flow (>=65% of recent volume), real reserve
  2–60 SOL, sized at the per-order cap (1% of real reserve).
- **Sleeve B (guardrail):** small 0.012 SOL entries on milder momentum
  (non-negative 250-slot move, >=40% buy flow) that accumulate the round
  trips on at least 20 distinct coins the guardrails require. B is capped at
  3 open positions in total and stops once its round-trip target is met, so
  it never crowds out sleeve A. A B position that later shows an A signal is
  topped up to A size.

Exits for both sleeves: +35% take-profit, -18% stop-loss, a 12% trailing
stop armed after a +25% run, and a max hold (1500 slots for A, 600 for B),
all evaluated on the offset-adjusted mark reserves.

Parameters were chosen for robustness across the four 6-hour quarters of the
dev window rather than the full-window optimum: in a local replay of the dev
data the bot netted -0.057 / +0.166 / -0.065 / +0.268 SOL across the quarters
with 23–26 guardrail round trips each and max drawdown under 2.5%.

## License

MIT — see `LICENSE`.
