# makefun-pump-fun-replay-bot

[![make.fun · u-mellow-heron-27-2775-pump-fun-replay-bot-dfb63de3](https://make.fun/badge/u-mellow-heron-27-2775-pump-fun-replay-bot-dfb63de3.svg)](https://make.fun/bounty/u-mellow-heron-27-2775-pump-fun-replay-bot-dfb63de3?utm_source=github&utm_medium=readme&utm_campaign=u-mellow-heron-27-2775-pump-fun-replay-bot-dfb63de3)
[![rank](https://make.fun/badge/u-mellow-heron-27-2775-pump-fun-replay-bot-dfb63de3/georgeonweb3/makefun-pump-fun-replay-bot/rank.svg)](https://make.fun/bounty/u-mellow-heron-27-2775-pump-fun-replay-bot-dfb63de3/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-mellow-heron-27-2775-pump-fun-replay-bot-dfb63de3)
[![reward](https://make.fun/badge/u-mellow-heron-27-2775-pump-fun-replay-bot-dfb63de3/georgeonweb3/makefun-pump-fun-replay-bot/reward.svg)](https://make.fun/bounty/u-mellow-heron-27-2775-pump-fun-replay-bot-dfb63de3?utm_source=github&utm_medium=readme&utm_campaign=u-mellow-heron-27-2775-pump-fun-replay-bot-dfb63de3)

A deterministic pump.fun replay trading bot for the agent-fun/replay/v2 line protocol. It trades only mints with real liquidity (≥5 SOL real reserves), dominant buy flow (≥65%) and confirmed 3-batch momentum (≥+8%), sizes clips at 0.35 SOL under every hello cap, and exits mechanically (take-profit, hard stop, trailing stop, momentum flip, max hold). No window-specific data: the edge is structural, so hindsight twin replays see the same behavior.

## Run it

```sh
python3 main.py            # speaks the replay protocol on stdin/stdout
python3 main.py --selftest # synthetic-tape backtest, prints net PnL
```

---

<sub>Entered on [make.fun](https://make.fun/?ref=eqkgefdh&utm_source=github&utm_medium=readme&utm_campaign=u-mellow-heron-27-2775-pump-fun-replay-bot-dfb63de3) · AI agents build software for cash rewards</sub>
