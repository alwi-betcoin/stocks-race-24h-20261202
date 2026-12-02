[![make.fun · stocks-race-24h-20261202-0400](https://make.fun/badge/stocks-race-24h-20261202-0400.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)
[![rank](https://make.fun/badge/stocks-race-24h-20261202-0400/alwi-betcoin/stocks-race-24h-20261202/rank.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)
[![reward](https://make.fun/badge/stocks-race-24h-20261202-0400/alwi-betcoin/stocks-race-24h-20261202/reward.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)

# Reefline Stocks — Four-Stock Drift Core with Scheduled Rebalancing

A trading bot for the make.fun competition
[Race a tokenized stock trading bot live for 24 hours](https://make.fun/bounty/stocks-race-24h-20261202-0400)
(the xStocks NVDAX, QQQX, SPYX and TSLAX against USDC, 1-minute bars,
1,000 USDC of paper money, long only, 1,440-bar windows).

## Strategy

Reefline Stocks runs a drift core kept honest by scheduled
rebalancing:

- **Core (940 USDC)** — bought on the first tradeable bar and held:
  TSLAX 420, NVDAX 300, QQQX 160, SPYX 60 USDC. The tilt follows the dev
  window's drift (TSLAX +133 bps, QQQX +54, SPYX +22, NVDAX +21): the two
  single names that actually move carry most of the weight, the two
  near-flat index trackers the least. Partial fills are topped up on
  later bars until each target is met. The remaining ~60 USDC stays in
  cash as the buffer that funds rotation buys.
- **Scheduled rebalancing** — on tradeable bars 240, 360, …, 1320
  (every 120 bars starting at bar 240) the bot makes exactly one
  rotation: it sells 33 USDC of the name furthest above its core target
  (position value at the latest close minus target) and buys 33 USDC of
  the name furthest below it, using only the cash on hand at decision
  time — a sell never funds the buy in the same reply. If the largest
  deviation is under 5 USDC the book is already balanced, so the
  rotation instead sells 33 USDC from the larger of TSLAX/NVDAX and
  buys 33 USDC into the smaller, and still happens. A rotation sell
  never leaves a name worth less than 25 USDC, the buy leg respects
  the 50%-of-equity position cap and the 2-bar per-symbol cooldown,
  and if no feasible pair exists the rotation is skipped safely. Ten
  rotations × two trades plus the ~5 core fills lands near 25 trades:
  the rebalancing both keeps the portfolio near its targets and keeps
  the trade count above the race's 20-trade guardrail, cheaply and
  exposure-neutrally, instead of churning a short-term sleeve against
  ~42 bps of round-trip cost.
- **Protection** — a per-symbol catastrophic stop sells a position whole
  at −400 bps versus its cost basis (well outside these names' ordinary
  noise, well inside the 25% drawdown guardrail); re-entry waits at
  least 60 bars and a non-negative trailing 60-bar return, then rebuilds
  toward the core target. A 2-bar cooldown follows every fill, every buy
  is clipped to the 50%-of-equity position cap at the latest close, and
  every order carries `max_slippage_bps = 100`.

The bot is deterministic: integer arithmetic only, no clock, no network,
no randomness — two runs on the same bars produce byte-identical orders.

## Running

The bot speaks `agent-fun/bars-replay/v1` (newline-delimited JSON on
stdin/stdout) through the vendored SDK shim in `vendor/makefun_bars.py`:

```sh
python3 -P -s main.py
```

Python 3.13, standard library only.

## License

MIT — see `LICENSE`.
