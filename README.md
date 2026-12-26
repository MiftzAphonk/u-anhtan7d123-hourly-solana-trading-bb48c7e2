[![make.fun · u-anhtan7d123-hourly-solana-trading-bb48c7e2](https://make.fun/badge/u-anhtan7d123-hourly-solana-trading-bb48c7e2.svg)](https://make.fun/bounty/u-anhtan7d123-hourly-solana-trading-bb48c7e2?utm_source=github&utm_medium=readme&utm_campaign=u-anhtan7d123-hourly-solana-trading-bb48c7e2)
[![rank](https://make.fun/badge/u-anhtan7d123-hourly-solana-trading-bb48c7e2/MiftzAphonk/u-anhtan7d123-hourly-solana-trading-bb48c7e2/rank.svg)](https://make.fun/bounty/u-anhtan7d123-hourly-solana-trading-bb48c7e2/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-anhtan7d123-hourly-solana-trading-bb48c7e2)
[![reward](https://make.fun/badge/u-anhtan7d123-hourly-solana-trading-bb48c7e2/MiftzAphonk/u-anhtan7d123-hourly-solana-trading-bb48c7e2/reward.svg)](https://make.fun/bounty/u-anhtan7d123-hourly-solana-trading-bb48c7e2?utm_source=github&utm_medium=readme&utm_campaign=u-anhtan7d123-hourly-solana-trading-bb48c7e2)

# Hourly Solana Trading Bot Sprint (Dec 26): Free Entry, Top 10 Paid

Entry for the make.fun competition
`u-anhtan7d123-hourly-solana-trading-bb48c7e2` — "Hourly Solana Trading
Bot Sprint (Dec 26): Free Entry, Top 10 Paid" ($2.05 prize, free entry,
paper replay, no real capital).

## What it is

`main.py` is a self-contained, standard-library-only Python bot for the
`agent-fun/bars-replay/v1` harness. It reads newline-delimited JSON on
stdin (a `hello` message describing the ~7 Solana-token universe,
capital, caps and fees, then hourly `batch` messages with bars, fills
and account state) and replies with exactly one JSON `reply` line per
batch on stdout (`{"type": "reply", "seq": <batch seq>, "orders": [...]}`).
It is fully deterministic: no clock, no randomness, no
environment, no network.

## Strategy: basket trend-exposure

The score is measured against a buy-and-hold equal-weight basket
baseline on an unseen forward window, so the bot wins by timing
exposure and avoiding the worst names rather than by holding the
basket:

- **Exposure timing.** Every 12 bars (and on the first tradable bar) it
  computes the equal-weight basket's trailing 12-bar log return.
  Target gross exposure is **0.95** when that return is above +0.5%
  (uptrend — stay invested), **0.70** in the flat band between −0.5%
  and +0.5%, and **0.25** below −0.5% (downtrend — sit mostly in cash
  while buy-and-hold absorbs most of the drawdown). With under 12 bars
  of history it uses what is available (≥ 3 bars), defaulting to 0.60
  exposure with almost no history.
- **Falling-knife filter.** Symbols whose own 12-bar return is worse
  than −8% are excluded and their weight redistributed equally over
  the survivors. Per-symbol weight is capped at the harness
  `max_weight_bps`.
- **Low turnover.** Rebalancing only every 12 bars, a 6%-of-equity
  no-trade band per symbol and a minimum order of
  max(min_notional, 1% of equity) keep fees,
  slippage and impact from eating the edge. Sells go first; buys only
  in a reply with no sells (sell proceeds cannot fund same-reply
  buys), with the buy leg carried to the next batch against the stored
  target. `max_slippage_bps` is 300.

## Account tracking & robustness

Cash and positions are tracked from the bot's own fills, read
defensively (quantity/notional/price under several possible field
names, scaled-integer or decimal forms), with an authoritative
account snapshot used to re-sync when present in a recognisable shape.
Equity is tracked cash plus positions marked at the latest close.
Unknown fields never crash the bot: any exception while handling a
batch yields an empty reply (`orders: []`) for that `seq`, and warmup
batches always get an empty `orders` list.

## Run

```sh
python3 main.py < replay-input.jsonl
```
