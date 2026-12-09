#!/usr/bin/env python3
"""BTC Ledger trend bot (Python 3.13, standard library only).

Reads one JSON candle line per 15-minute step on stdin
{"asset","t","open","high","low","close","volume"} with prices as decimal
integer strings in pBTC per whole unit, and answers each line with exactly
one JSON decision line: {"action":"hold"} | {"action":"buy","pct":N} |
{"action":"sell","pct":N}. Deterministic: no randomness anywhere.

Idea: trade only sustained multi-hour trends, in size, and otherwise sit in
BTC. Three assets (ETH, SOL, RAY) are quoted in BTC, so a position is a bet
that the asset outruns BTC. Most 15-minute moves are noise; the bot waits
until the 6-hour and 12-hour returns and the price-vs-average all agree the
asset is in an uptrend, buys most of its holdings, scales in once more while
the trend persists, and rides it until the trend clearly breaks, a trailing
stop trips, or the portfolio drawdown guard fires. Full reasoning in
STRATEGY.md.
"""

import json
import math
import sys

STEP_MS = 15 * 60_000
PBTC = 10 ** 12
START_PBTC = PBTC
LAST_STEP = 287  # orders decided on the 288th step never fill

# --- strategy constants (see STRATEGY.md) ---
GUARD_DD = 0.035        # portfolio drawdown that liquidates everything
GUARD_COOLDOWN = 24     # steps with no new buys after a guard liquidation
TRAIL = 0.04            # trailing stop: sell 4% below the peak close since entry
STOPLOSS = 0.04         # hard stop: sell 4% below the entry fill price
EXIT_R24 = 0.010        # trend-break exit: 6h return at or below -1% (x asset mult)
EXIT_SMA = 0.005        # trend-break exit: close 0.5% below its 6h average
MIN_HOLD = 12           # steps before a trend-break exit may fire
REENTRY_COOL = 8        # steps after an exit before the asset may be re-bought
BUY_R24 = 0.015         # entry: 6h return at least 1.5% (x asset mult)
BUY_R12 = 0.010         # entry: 3h return at least 1.0%
BUY_R48 = 0.010         # entry: 12h return at least 1.0% (x asset mult), once known
BUY_PCT = 70            # first buy: 70% of total holdings
BUY_PCT_STRONG = 80     # first buy when the 6h return is at least 4% (x mult)
STRONG_R24 = 0.04
SCALE_PCT = 20          # scale-in: a further 20% while the trend persists
SCALE_GAP = 16          # steps between scale-ins on one position
MAX_EXPOSURE = 0.95     # never deploy more than 95% of holdings
NO_BUY_AFTER = 280      # no new buys in the last 8 steps
ASSET_MULT = {"ETH": 1.0, "SOL": 1.25, "RAY": 2.5}  # RAY is far noisier: demand more

HOLD = '{"action":"hold"}'


def after_fee(x):
    return (x * 9970) // 10000


class Bot:
    """One bot instance: an exact integer mirror of the ledger plus the trend
    signals. The mirror is what keeps sizing honest -- a buy is only issued
    when the mirrored BTC balance can cover it, so the bot never books an
    order the replay would reject, and its view of holdings never drifts."""

    def __init__(self):
        self.btc = START_PBTC
        self.qty = {}            # asset -> qty in 1e-12 units
        self.latest = {}         # asset -> latest close, pBTC per unit
        self.pending = {}        # asset -> (side, amount, t) of the order waiting to fill
        self.closes = {}         # asset -> list of closes, BTC per unit (float, signals only)
        self.entry_price = {}    # asset -> fill open of the current position, BTC per unit
        self.peak_close = {}     # asset -> highest close since entry, BTC per unit
        self.entry_step = {}     # asset -> step the current position filled
        self.exit_cool = {}      # asset -> earliest step it may be re-bought
        self.step = -1
        self.last_t = None
        self.equity_peak = START_PBTC
        self.cooldown_until = -1

    # -- ledger mirror --
    def equity(self):
        e = self.btc
        for a, q in self.qty.items():
            if q:
                e += (q * self.latest[a]) // PBTC
        return e

    def _resolve_pending(self, asset, t, open_p):
        """Apply the fill of the order decided on this asset's previous line:
        it filled at this candle's open exactly when this is the very next
        step; otherwise it was rejected (no candle at the next step) and
        nothing changed."""
        pend = self.pending.pop(asset, None)
        if pend is None:
            return
        side, amount, pt = pend
        if t != pt + STEP_MS:
            return
        if side == "buy":
            q = (after_fee(amount) * PBTC) // open_p
            if q == 0:
                return
            self.btc -= amount
            self.qty[asset] = self.qty.get(asset, 0) + q
            self.entry_price[asset] = open_p / PBTC
            self.peak_close[asset] = open_p / PBTC
            self.entry_step[asset] = self.step
        else:
            gross = (amount * open_p) // PBTC
            self.btc += after_fee(gross)
            self.qty[asset] = self.qty.get(asset, 0) - amount
            if self.qty.get(asset, 0) == 0:
                self.entry_price.pop(asset, None)
                self.peak_close.pop(asset, None)
                self.entry_step.pop(asset, None)
                self.exit_cool[asset] = self.step + REENTRY_COOL

    # -- signals (floats; money stays integer) --
    def _ret(self, asset, n):
        h = self.closes.get(asset, [])
        if len(h) < n + 1:
            return None
        return h[-1] / h[-1 - n] - 1.0

    def _sma(self, asset, n):
        h = self.closes.get(asset, [])
        if len(h) < n:
            return None
        return sum(h[-n:]) / n

    def _order(self, asset, t, side, pct):
        """Book an order exactly as the replay will: a buy spends
        floor(E*pct/100) and is only issued when the mirrored BTC balance
        covers it after the buys already waiting; a sell sells that much at
        the latest close, or the whole position. Returns the decision line,
        or None when the replay would reject the order."""
        eq = self.equity()
        want = (eq * pct) // 100
        if side == "buy":
            waiting = sum(a for (s, a, _) in self.pending.values() if s == "buy")
            if want > self.btc - waiting:
                return None
            self.pending[asset] = ("buy", want, t)
        else:
            q = (want * PBTC) // self.latest[asset]
            self.pending[asset] = ("sell", min(q, self.qty.get(asset, 0)), t)
        return '{"action":"%s","pct":%d}' % (side, pct)

    # -- one line --
    def decide(self, line):
        try:
            c = json.loads(line)
        except ValueError:
            return HOLD
        if not isinstance(c, dict):
            return HOLD
        asset, t = c.get("asset"), c.get("t")
        open_s, close_s = c.get("open"), c.get("close")
        if (not isinstance(asset, str) or type(t) is not int
                or not isinstance(open_s, str) or not open_s.isdigit()
                or not isinstance(close_s, str) or not close_s.isdigit()
                or len(open_s) > 20 or len(close_s) > 20):
            return HOLD
        open_p, close_p = int(open_s), int(close_s)
        if open_p <= 0 or close_p <= 0:
            return HOLD

        if self.last_t is None or t != self.last_t:
            self.step += 1
            self.last_t = t
        step = self.step
        self._resolve_pending(asset, t, open_p)
        self.latest[asset] = close_p
        close_f = close_p / PBTC
        self.closes.setdefault(asset, []).append(close_f)
        if asset in self.peak_close and close_f > self.peak_close[asset]:
            self.peak_close[asset] = close_f

        eq = self.equity()
        if eq > self.equity_peak:
            self.equity_peak = eq
        dd = 1.0 - eq / self.equity_peak

        if step >= LAST_STEP:
            return HOLD  # orders on the last step never fill

        mult = ASSET_MULT.get(asset, 1.5)

        # Drawdown guard: liquidate any holding, then sit out the cooldown.
        if dd >= GUARD_DD and self.qty.get(asset, 0) > 0:
            self.cooldown_until = step + GUARD_COOLDOWN
            return self._order(asset, t, "sell", 100) or HOLD
        if step < self.cooldown_until:
            return HOLD

        holding = self.qty.get(asset, 0) > 0 or asset in self.pending
        if holding:
            if self.qty.get(asset, 0) == 0:
                return HOLD  # a buy is still waiting to fill; never stack orders
            trail = close_f / self.peak_close[asset] - 1.0
            entry_ret = close_f / self.entry_price[asset] - 1.0
            if entry_ret <= -STOPLOSS or trail <= -TRAIL:
                return self._order(asset, t, "sell", 100) or HOLD
            r12 = self._ret(asset, 12)
            r24 = self._ret(asset, 24)
            sma24 = self._sma(asset, 24)
            broke = (r24 is not None and r24 <= -EXIT_R24 * mult) or \
                (sma24 is not None and close_f < sma24 * (1 - EXIT_SMA))
            if step - self.entry_step[asset] >= MIN_HOLD and broke:
                return self._order(asset, t, "sell", 100) or HOLD
            # Scale in: the trend is still strong after the position has had
            # time to prove itself, and there is room under the exposure cap.
            # The second leg only deploys if the rally is real, so a false
            # breakout costs just the first leg. One scale-in per gap.
            if (r24 is not None and r12 is not None
                    and r24 >= BUY_R24 * mult and r12 >= BUY_R12
                    and step - self.entry_step[asset] >= SCALE_GAP
                    and step < NO_BUY_AFTER):
                exposure = (eq - self.btc) / eq if eq > 0 else 0.0
                if exposure + SCALE_PCT / 100.0 <= MAX_EXPOSURE:
                    self.entry_step[asset] = step
                    return self._order(asset, t, "buy", SCALE_PCT) or HOLD
            return HOLD

        # Not holding: enter only on a confirmed multi-hour uptrend.
        if step >= NO_BUY_AFTER or step < self.exit_cool.get(asset, -1):
            return HOLD
        r12 = self._ret(asset, 12)
        r24 = self._ret(asset, 24)
        r48 = self._ret(asset, 48)
        if r12 is None or r24 is None:
            return HOLD
        sma24 = self._sma(asset, 24)
        if sma24 is None or close_f <= sma24:
            return HOLD
        exposure = (eq - self.btc) / eq if eq > 0 else 0.0
        if exposure >= MAX_EXPOSURE:
            return HOLD
        if not (r24 >= BUY_R24 * mult and r12 >= BUY_R12):
            return HOLD
        if r48 is not None and r48 < BUY_R48 * mult:
            return HOLD
        pct = BUY_PCT_STRONG if r24 >= STRONG_R24 * mult else BUY_PCT
        return self._order(asset, t, "buy", pct) or HOLD


def main():
    bot = Bot()
    out = sys.stdout
    src = sys.stdin.buffer
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        out.write(bot.decide(line) + "\n")
        out.flush()


main()
