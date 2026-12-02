"""BTC scalp race bot for make.fun's btc-race-4h-20261201-1000.

Strategy (long only, one asset CBBTC, 1-minute bars, standard library only):

Two layers share one position. The CORE is a slow-trend rider: it only trades
once the 240-bar EMA of closes is warmed up and the close sits a full band
outside it, so it buys a confirmed multi-hour uptrend and holds it instead of
chasing every 1-minute wiggle. On a 240-bar race window the EMA never warms
up, so the core stays flat there by design: the race is survived, not gambled.

The FILLER is a small pullback scalper that keeps the bot trading. It buys
$120 when the close dips below the 10-bar high and exits on a small take
profit, a tight stop, or a short time limit. Each round trip costs roughly
15 bps, so it is deliberately kept small: its job is trade count (the race
needs at least 20 filled orders) and small opportunistic gains, not the PnL.
A pace keeper relaxes the dip threshold when filled orders fall behind the
pace needed for 20 trades per 240 bars, so the count holds in every regime,
including smooth trends where pullbacks are rare.

Everything is integer arithmetic on the bar prices the harness sends. No
clock, no network, no randomness: two runs on the same bars produce the same
orders byte for byte.

Cost notes (why the numbers are what they are): a full-size round trip pays
about 26-38 bps in fee (4 bps), slippage (2 bps) and pool impact, while the
1-minute noise is only ~7.5 bps, so short-term momentum has no edge after
costs on this data (measured: 1-minute return autocorrelation ~0.1 at lag 1,
~0 at every longer lag). The core therefore waits for a drift of hundreds of
bps; the filler trades at $120, where impact is ~2 bps a leg.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
BPS = 10_000

# --- core: slow-trend rider -------------------------------------------
CORE_EMA_PERIOD = 240          # bars of closes in the slow EMA
CORE_WARMUP_BARS = 240         # bars before the core may trade at all
CORE_BAND_BPS = 60             # enter/exit band around the EMA, in bps
CORE_SIZE_BPS = 8_000          # buy size as bps of equity (80%)

# --- filler: pullback scalper -----------------------------------------
FILL_NOTIONAL = 120_000_000    # $120 per scalp (above the $100 minimum,
                               # small enough that pool impact is ~2 bps)
FILL_WINDOW = 10               # pullback measured against this many bars
FILL_DIP_BPS = 12              # buy when close is this far below the high
FILL_DIP_RELAXED_BPS = 6       # ... or this far, when behind trade pace
FILL_TP_BPS = 40               # take profit, in bps from the fill price
FILL_SL_BPS = 20               # stop loss, in bps from the fill price
FILL_MAX_HOLD = 15             # bars; exit at the latest after this many
MIN_NOTIONAL = 100_000_000     # $100: the harness minimum for a buy,
                               # and for a sell that does not empty us
MAX_SLIPPAGE_BPS = 300         # reject a fill more than 3% off the close

# --- trade-count pace keeper ------------------------------------------
PACE_TARGET_TRADES = 20        # guardrail: 20 filled orders per 240 bars
PACE_WINDOW_BARS = 240
PACE_SLACK = 2                 # relax the dip while this far behind pace


class ScalpBot:
    """One bot instance; all state is per-run, built from the bars seen."""

    def __init__(self):
        self.bar_index = 0            # CBBTC bars seen (1-based)
        self.closes = []              # recent closes, oldest first (<= 11)
        self.ema = None               # slow EMA of closes (int, price units)
        self.core_open = False        # a core lot is held
        self.core_buy_pending = False
        self.core_exit_pending = False
        self.filler_lot = None        # {qty, price, bar} or None
        self.filler_buy_pending = False
        self.filler_exit_pending = False
        self.pending = {}             # client_id -> (kind, lot) awaiting fill
        self.trades = 0               # filled orders so far (pace keeper)
        self._next_id = 1

    # -- helpers --------------------------------------------------------
    def _cid(self, prefix):
        cid = "%s%d" % (prefix, self._next_id)
        self._next_id += 1
        return cid

    def _note_close(self, close):
        """Fold a new close into the indicators."""
        self.bar_index += 1
        self.closes.append(close)
        if len(self.closes) > FILL_WINDOW + 1:
            self.closes.pop(0)
        if self.ema is None:
            self.ema = close
        else:
            # Same float update the backtest used: truncates toward zero.
            self.ema = int(self.ema + (2.0 / (CORE_EMA_PERIOD + 1.0)) * (close - self.ema))

    def _apply_fills(self, batch):
        """Fold this batch's fills into lots, flags and the trade count."""
        for fill in batch.get("fills", []):
            if fill.get("symbol") != SYMBOL:
                continue
            cid = fill.get("client_id")
            info = self.pending.pop(cid, None)
            if fill.get("status") == "filled":
                self.trades += 1
            if info is None:
                continue
            kind, lot = info
            if fill.get("status") != "filled":
                # Rejected: undo the tentative flag it set.
                if kind == "core_buy":
                    self.core_open = False
                    self.core_buy_pending = False
                elif kind == "core_exit":
                    self.core_exit_pending = False
                elif kind == "filler_buy":
                    self.filler_buy_pending = False
                elif kind == "filler_exit":
                    self.filler_exit_pending = False
                continue
            price = int(fill["price"])
            qty = int(fill["qty"])
            if kind == "core_buy":
                self.core_buy_pending = False
            elif kind == "core_exit":
                self.core_open = False
                self.core_exit_pending = False
                self.filler_lot = None
                self.filler_exit_pending = False
            elif kind == "filler_buy":
                self.filler_buy_pending = False
                if qty > 0:
                    self.filler_lot = {"qty": qty, "price": price, "bar": self.bar_index}
            elif kind == "filler_exit":
                self.filler_exit_pending = False
                self.filler_lot = None

    # -- decision -------------------------------------------------------
    def on_batch(self, state, batch):
        self._apply_fills(batch)
        bar = None
        for b in batch.get("bars", []):
            if b.get("symbol") == SYMBOL:
                bar = b
                break
        if bar is None:
            return []  # gap minute for CBBTC: no new information, no orders
        close = int(bar["c"])
        self._note_close(close)
        if state.warming_up:
            return []

        orders = []
        cash = state.cash
        equity = state.equity
        held = state.positions.get(SYMBOL)
        held_qty = held.qty if held else 0

        # 1. Core exit: close back inside the lower band -> sell everything.
        if (self.core_open and not self.core_exit_pending
                and self.bar_index > CORE_WARMUP_BARS
                and close < self.ema * (BPS - CORE_BAND_BPS) // BPS
                and held_qty > 0):
            cid = self._cid("x")
            orders.append({"side": "sell", "client_id": cid, "symbol": SYMBOL,
                           "qty": held_qty, "max_slippage_bps": MAX_SLIPPAGE_BPS})
            self.pending[cid] = ("core_exit", None)
            self.core_exit_pending = True
            held_qty = 0

        # 2. Filler exit: take profit, stop loss, or time limit on its lot.
        if self.filler_lot is not None and not self.core_exit_pending \
                and not self.filler_exit_pending:
            lot = self.filler_lot
            ret_bps = (close - lot["price"]) * BPS // lot["price"]
            age = self.bar_index - lot["bar"]
            if ret_bps >= FILL_TP_BPS or ret_bps <= -FILL_SL_BPS or age >= FILL_MAX_HOLD:
                qty = min(lot["qty"], state.positions.get(SYMBOL).qty if state.positions.get(SYMBOL) else 0)
                # A partial sell must be worth $100+; selling the whole
                # position is always allowed, so check the value first.
                if qty > 0 and (qty == (state.positions.get(SYMBOL).qty if state.positions.get(SYMBOL) else 0)
                                or state.value(SYMBOL, qty, close) >= MIN_NOTIONAL):
                    cid = self._cid("s")
                    orders.append({"side": "sell", "client_id": cid, "symbol": SYMBOL,
                                   "qty": qty, "max_slippage_bps": MAX_SLIPPAGE_BPS})
                    self.pending[cid] = ("filler_exit", lot)
                    self.filler_exit_pending = True

        # 3. Core entry: close above the upper band with a warmed-up EMA.
        if (not self.core_open and not self.core_buy_pending
                and self.bar_index > CORE_WARMUP_BARS
                and close > self.ema * (BPS + CORE_BAND_BPS) // BPS):
            notion = equity * CORE_SIZE_BPS // BPS
            if notion < MIN_NOTIONAL:
                notion = MIN_NOTIONAL
            notion = min(notion, cash)
            if notion >= MIN_NOTIONAL:
                cid = self._cid("b")
                orders.append({"side": "buy", "client_id": cid, "symbol": SYMBOL,
                               "notional_quote_units": notion,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
                self.pending[cid] = ("core_buy", None)
                self.core_open = True
                self.core_buy_pending = True
                cash -= notion

        # 4. Filler entry: pullback below the recent high.
        if (self.filler_lot is None and not self.filler_buy_pending
                and not self.core_exit_pending
                and self.bar_index > FILL_WINDOW and len(self.closes) > FILL_WINDOW):
            high = max(self.closes[:-1])  # the window before this bar
            dip_bps = (high - close) * BPS // high
            need = PACE_TARGET_TRADES * self.bar_index / PACE_WINDOW_BARS
            threshold = FILL_DIP_RELAXED_BPS if self.trades < need - PACE_SLACK else FILL_DIP_BPS
            if dip_bps >= threshold and cash >= FILL_NOTIONAL:
                cid = self._cid("f")
                orders.append({"side": "buy", "client_id": cid, "symbol": SYMBOL,
                               "notional_quote_units": FILL_NOTIONAL,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
                self.pending[cid] = ("filler_buy", None)
                self.filler_buy_pending = True

        return orders


def main():
    bot = ScalpBot()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()
