# Strategy: slow trend-following with a drawdown guard

## The idea in one paragraph

Most 15-minute moves in ETH/SOL/RAY quoted in BTC are noise, and every trade
costs 0.3% plus a fill at the next candle's open. So this bot trades rarely
and in size: it sits in BTC until an asset shows a sustained multi-hour
uptrend, buys 70% of total holdings, scales in a further 20% while the trend
persists, and rides the position until the trend clearly breaks, a trailing
stop trips, or the portfolio drawdown guard fires. In a flat or falling
market it does nothing and keeps its 1 BTC.

## Entry

On each asset's line the bot looks at the closes it has seen:

- 6-hour return (24 candles) at least **+1.5%**, 3-hour return (12 candles) at
  least **+1.0%**, 12-hour return (48 candles, once 48 closes exist) at least
  **+1.0%**;
- the close above its 6-hour simple moving average (the asset is actually in
  an uptrend, not just bouncing);
- per-asset strictness, because the assets are not equally noisy: the
  thresholds are multiplied by 1.0 for ETH, 1.25 for SOL and 2.5 for RAY
  (RAY's 15-minute chop routinely prints ±1.5% 3-hour moves that reverse, so
  it must show a much stronger trend to qualify).

First buy is **70% of total holdings**, or **80%** when the 6-hour return is
at least 4% (× multiplier). No new buys in the last 8 steps, and never more
than 95% of holdings deployed. An asset may not be re-bought within 8 steps
of an exit.

## Scale-in

If the position is still held, the trend is still strong at least 16 steps
after the entry filled, and there is room under the 95% cap, the bot buys a
further **20% of total holdings**. The second leg only deploys if the rally
is real, so a false breakout costs just the first leg. At most one scale-in
per 16 steps.

## Exit

- **Trailing stop:** sell 100% when the close falls 4% below the highest
  close since entry.
- **Hard stop:** sell 100% when the close falls 4% below the entry fill price.
- **Trend break:** after holding at least 12 steps, sell 100% when the
  6-hour return turns to −1% (× multiplier) or the close drops 0.5% below its
  6-hour average.
- **Drawdown guard:** if total holdings fall 3.5% below their peak, liquidate
  every position (100% sells as each asset's line arrives) and buy nothing
  for the next 24 steps.

## Bookkeeping (why the bot never drifts from the replay)

The bot keeps an exact integer mirror of the ledger: BTC balance in pBTC,
quantities in 10^-12 units, latest closes, and pending orders. A pending
order is resolved when the asset's next line arrives: it filled at that
candle's open exactly when the line is one step later, otherwise it was
rejected and nothing changed. A buy is only issued when the mirrored BTC
balance covers its spend after the buys already waiting, so the bot never
books an order the replay would reject. Money is always integer pBTC;
floats are used only for signal ratios. The bot is fully deterministic (no
randomness), answers every line, never trades on the last step (orders there
never fill), and writes nothing to stderr.

## Practice-window result (Dec 1–4, 2026, 288 steps)

Simulated with an exact mirror of the kit's ledger engine, running the real
`main.py` as a subprocess:

- Final BTC **1.0530**, worst drawdown **1.65%**, score **1.0356**,
  2 filled trades, 0 rejected orders.
- Reference points on the same window: the kit's momentum baseline scores
  0.6209 (final 0.7880 BTC, 21.20% drawdown, 440 trades); buy-and-hold ETH
  scores 1.0689. This bot gives up some of the late rally to buy-and-hold in
  exchange for never being exposed in a downtrend: on the same candles run
  in reverse (a falling market) it makes no trades at all and scores 1.0000,
  where buy-and-hold ETH scores 0.8150 and momentum 0.5571.
- The flat first half of the practice window: no trades, score 1.0000.
