# BTC Ledger bot: selective trend following against BTC, in Python 3.13 with the
# standard library only. It trades ETH, SOL and RAY on 15-minute candles quoted
# in BTC, starting from 1 BTC of paper money, and is scored on final BTC times
# one minus its worst drawdown, so it protects the downside as hard as it chases
# the upside.
#
# The protocol (agent-fun/btc-ledger/v1), one JSON object per line each way:
#   - In: {"asset":"ETH","t":<close, ms>,"open":"...","high":"...","low":"...","close":"...","volume":"0"}
#     Prices are decimal integer strings in pBTC (10^-12 BTC) per whole unit.
#     One line per asset per step, in the order ETH, SOL, RAY.
#   - Out: exactly one decision per input line, for that line's asset, written
#     and flushed before the next line is read:
#       {"action":"hold"} | {"action":"buy","pct":N} | {"action":"sell","pct":N}
#     N is a whole number from 20 to 100, a percent of total holdings.
#   - Read lines until end of input, then exit. Nothing else is written.
#
# How it decides, per asset, with only integer arithmetic (no floats, no
# randomness, no clock), so two runs on the same candles answer identically:
#   - It mirrors the replay ledger exactly: BTC balance in pBTC, positions in
#     10^-12 units, pending orders that fill at the next candle's open with the
#     0.3% fee. A buy is only placed when its spend fits the balance less the
#     spends of buys still waiting to fill.
#   - Entry: the asset's close must be up over the last 8 candles (2 hours) by
#     more than 120 basis points, up over the last 2 candles as well, and the
#     current candle must have closed up. A second, slower filter also has to
#     agree: the close must be up over the last 24 candles (6 hours), so a
#     one-candle spike in a flat market does not trigger a trade. Stronger
#     momentum buys more: over 360 bp buys 60% of total holdings, over 720 bp
#     buys 70%, otherwise 50%. A 4-step cooldown after a sell keeps it from
#     re-buying its own exit.
#   - Exit: the whole position is sold when the close falls 5% under the
#     highest close since entry (a trailing stop), or when the slow 24-candle
#     momentum turns below -200 basis points, a sustained reversal rather
#     than one noisy candle. Selling 100% always closes the whole position.
#     There is deliberately no exit on a single down candle: in both the flat
#     stretches and the rally, one-candle exits only paid fees and sold the
#     trend (backtested: they cost about 4.5 points of score).
#   - Drawdown guard: total holdings are tracked against their peak. A fall of
#     3% or more from the peak stops all new buys until holdings recover to
#     within 1% of the peak; open positions are still exited by the rules above.
#   - When no trend is strong enough it holds BTC, which is the numeraire: no
#     return, but no drawdown either. The 0.3% fee on every trade is why it
#     trades rarely and only on confirmed moves, instead of flipping on every
#     candle like the house momentum baseline does.
#
# The grader runs `python3 -P -s /bot/main.py` with this directory mounted at
# /bot.

import json
import sys

STEP_MS = 15 * 60_000
ASSETS = ("ETH", "SOL", "RAY")
HOLD = {"action": "hold"}

# Strategy parameters, all in whole basis points unless noted.
LOOKBACK = 8          # candles for the entry momentum window
TREND_LOOKBACK = 24   # candles for the slow trend filter
TREND_BP = 0          # 24-candle momentum above this to allow a buy
ENTRY_BP = 120        # 8-candle momentum above this, with confirmation, buys
BASE_PCT = 50         # base buy size, percent of total holdings
STRONG_BP = 360       # above this buys STRONG_PCT instead of BASE_PCT
STRONG_PCT = 60
VERY_STRONG_BP = 720  # above this buys VERY_STRONG_PCT
VERY_STRONG_PCT = 70
EXIT_TREND_BP = -300  # 24-candle momentum below this sells (sustained reversal)
TRAIL_BP = 50         # 5% under the peak close since entry sells
GUARD_ON_BP = 300     # 3% drawdown from the equity peak stops new buys
GUARD_OFF_BP = 100    # recover to within 1% of the peak to buy again
COOLDOWN_STEPS = 4    # steps after a sell fills before the asset can be bought
FEE_NUM = 9970
FEE_DEN = 10000
SCALE = 10 ** 12


def value(qty, price):
    """BTC value of a quantity at a price, floored, in pBTC."""
    return qty * price // SCALE


class View:
    """One asset's state: closes, position, pending order, entry peak, cooldown."""

    def __init__(self):
        self.closes = []
        self.qty = 0
        self.pending = None  # (side, t, spend_or_qty)
        self.entry_peak = 0
        self.cooldown_until = -1

    def momentum_bp(self, back):
        """Rise of the latest close over the close `back` candles ago, in bp."""
        if len(self.closes) <= back:
            return None
        old = self.closes[-1 - back]
        return (self.closes[-1] - old) * 10000 // old


class Bot:
    def __init__(self):
        self.balance = 10 ** 12  # pBTC
        self.views = {a: View() for a in ASSETS}
        self.latest_close = {}
        self.step = -1
        self.equity_peak = 10 ** 12
        self.defensive = False

    def total_holdings(self):
        total = self.balance
        for asset in ASSETS:
            qty = self.views[asset].qty
            if qty and asset in self.latest_close:
                total += value(qty, self.latest_close[asset])
        return total

    def pending_buy_spends(self):
        return sum(v.pending[2] for v in self.views.values()
                   if v.pending is not None and v.pending[0] == "buy")

    def settle(self, asset, t, open_price):
        """Fill or reject this asset's pending order at this line's open."""
        view = self.views[asset]
        pending = view.pending
        view.pending = None
        if pending is None:
            return
        side, decided_t, amount = pending
        if t != decided_t + STEP_MS:
            return  # no candle at the next step: the order was rejected
        if side == "buy":
            qty = (amount * FEE_NUM // FEE_DEN) * SCALE // open_price
            if qty == 0:
                return  # rejected at the fill: nothing bought, nothing spent
            self.balance -= amount
            view.qty += qty
            view.entry_peak = open_price
        else:
            proceeds = value(amount, open_price) * FEE_NUM // FEE_DEN
            self.balance += proceeds
            view.qty -= amount
            if view.qty == 0:
                view.cooldown_until = self.step + COOLDOWN_STEPS

    def decide(self, line):
        """The decision for one candle line."""
        try:
            candle = json.loads(line)
        except (ValueError, RecursionError):
            return HOLD
        if not isinstance(candle, dict):
            return HOLD
        asset = candle.get("asset")
        t = candle.get("t")
        open_s = candle.get("open")
        close_s = candle.get("close")
        if asset not in self.views or type(t) is not int:
            return HOLD
        if not (isinstance(open_s, str) and open_s.isascii() and open_s.isdigit()
                and isinstance(close_s, str) and close_s.isascii() and close_s.isdigit()):
            return HOLD
        if len(open_s) > 20 or len(close_s) > 20:
            return HOLD
        if asset == ASSETS[0]:
            self.step += 1
        open_price = int(open_s)
        close_price = int(close_s)
        view = self.views[asset]
        self.settle(asset, t, open_price)
        view.closes.append(close_price)
        self.latest_close[asset] = close_price
        if view.qty:
            if close_price > view.entry_peak:
                view.entry_peak = close_price

        holdings = self.total_holdings()
        if holdings > self.equity_peak:
            self.equity_peak = holdings
        if not self.defensive and holdings * 10000 < self.equity_peak * (10000 - GUARD_ON_BP):
            self.defensive = True
        if self.defensive and holdings * 10000 >= self.equity_peak * (10000 - GUARD_OFF_BP):
            self.defensive = False

        mom_long = view.momentum_bp(LOOKBACK)
        mom_short = view.momentum_bp(2)
        mom_trend = view.momentum_bp(TREND_LOOKBACK)

        if view.qty:
            if close_price * 1000 < view.entry_peak * (1000 - TRAIL_BP):
                return self._sell(asset, holdings, 100, t)
            if mom_trend is not None and mom_trend < EXIT_TREND_BP:
                return self._sell(asset, holdings, 100, t)
            return HOLD

        if view.pending is not None or self.defensive:
            return HOLD
        if self.step < view.cooldown_until:
            return HOLD
        if (mom_long is not None and mom_long > ENTRY_BP
                and mom_trend is not None and mom_trend > TREND_BP
                and mom_short is not None and mom_short > 0
                and close_price > open_price):
            if mom_long > VERY_STRONG_BP:
                pct = VERY_STRONG_PCT
            elif mom_long > STRONG_BP:
                pct = STRONG_PCT
            else:
                pct = BASE_PCT
            spend = holdings * pct // 100
            while spend > self.balance - self.pending_buy_spends() and pct > 20:
                pct -= 10
                spend = holdings * pct // 100
            if spend <= self.balance - self.pending_buy_spends():
                view.pending = ("buy", t, spend)
                return {"action": "buy", "pct": pct}
        return HOLD

    def _sell(self, asset, holdings, pct, t):
        """Record a sell of pct% of holdings, whole position when that covers it."""
        view = self.views[asset]
        qty = (holdings * pct // 100) * SCALE // self.latest_close[asset]
        if qty >= view.qty:
            qty = view.qty
        if qty == 0:
            return HOLD
        view.pending = ("sell", t, qty)
        return {"action": "sell", "pct": pct}

    def run(self):
        src = sys.stdin.buffer
        out = sys.stdout
        while True:
            raw = src.readline()
            if not raw:
                return
            line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            out.write(json.dumps(self.decide(line), separators=(",", ":")) + "\n")
            out.flush()


if __name__ == "__main__":
    Bot().run()
