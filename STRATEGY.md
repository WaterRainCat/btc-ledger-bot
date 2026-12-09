# BTC Ledger bot: how it decides

A selective trend follower that trades ETH, SOL and RAY against BTC on
15-minute candles, starting from 1 BTC of paper money. It is scored on final
BTC times one minus its worst drawdown, so it protects the downside as hard
as it chases the upside.

## The core idea

Most candles are noise. In the practice window the whole move came in the
last 60 of 288 steps, while the house momentum baseline flipped on every
candle and lost 21% to whipsaw and fees (score 0.62). This bot trades rarely
and only on confirmed moves: 4 filled trades on the practice window, final
BTC 1.0669, worst drawdown 3.17%, score 1.0330 (hold scores 1.0000).

## Rules

All arithmetic is integer-only (basis points, pBTC), with no randomness and
no clock, so two runs on the same candles answer identically.

- **Ledger.** The bot mirrors the replay ledger exactly: BTC balance in pBTC,
  positions in 10^-12 units, pending orders that fill at the next candle's
  open with the 0.3% fee. A buy is only placed when its spend fits the
  balance less the spends of buys still waiting to fill. A sell of 100%
  always closes the whole position.
- **Entry.** For one asset: the close must be up over the last 8 candles by
  more than 120 basis points, up over the last 2 candles as well, the current
  candle must have closed up, and the close must also be up over the last 24
  candles (a slow filter, so a one-candle spike in a flat market does not
  trigger a trade). Stronger momentum buys more: over 360 bp buys 60% of
  total holdings, over 720 bp buys 70%, otherwise 50%. A 4-step cooldown
  after a sell keeps it from re-buying its own exit.
- **Exit.** The whole position is sold when the close falls 5% under the
  highest close since entry (a trailing stop), or when the 24-candle momentum
  turns below -300 basis points (a sustained reversal). There is deliberately
  no exit on a single down candle: backtesting showed one-candle exits only
  paid fees and sold the trend, costing about 4.5 points of score.
- **Drawdown guard.** Total holdings are tracked against their peak. A fall
  of 3% or more from the peak stops all new buys until holdings recover to
  within 1% of the peak; open positions are still exited by the rules above.
- **Otherwise it holds BTC.** BTC is the numeraire: no return, but no
  drawdown either. The 0.3% fee on every trade is why it trades rarely.

## Backtest (practice window, 2026-12-01 to 2026-12-04, 288 steps)

Replayed locally from the kit's frozen practice candles with an independent
re-implementation of the published rules. Two runs give byte-identical
decisions. Final BTC 1.0669, worst drawdown 3.17%, score 1.0330, 4 filled
trades, 864 of 864 lines answered, exit code 0.
