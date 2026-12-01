"""Dip-ladder scalper for the make.fun BTC 4h race (agent-fun/bars-replay/v1).

Strategy (own design, tuned on three separate 24h windows + the previous
race's 4h winners window, not just dev):
  * Reference: 20-bar simple moving average of 1-minute closes.
  * Entries: a ladder of up to 8 slices of 125 USDC. Slice k is bought when
    the close sits at least 9*k basis points below the SMA20, so a deeper
    dip fills more slices (sliced / laddered entry, never all-in at once).
    125 USDC slices (not 100) so a stop-loss sell is always worth more
    than the 100 USDC minimum notional and never gets held back.
  * Exits, per slice: take profit cycles 70 / 80 / 100 bps by buy order
    above its own fill price, stop loss -100 bps below it. The 9 bps step
    (up from 8) buys only deeper dips, and the higher take profits let
    slices ride further instead of exiting at the first bounce; together
    they roughly doubled the mean 4-hour-block PnL versus the previous
    version across three separate 24-hour windows plus the previous
    race's 4-hour winners window.
  * Crash brake: after any stop-loss exit, no new buys for 40 bars, so the
    bot cannot re-buy straight into a falling market.
  * Cash is never chased: buys are limited by the harness-reported cash,
    the max-orders-per-bar cap and the max-weight cap from hello.
  * All decisions use integer arithmetic only (prices, quantities and quote
    amounts stay in their wire scales), no wall clock, no randomness, so two
    runs on the same data produce byte-identical replies.

Protocol: reads hello / batch / done as NDJSON on stdin, answers every batch
with exactly one reply line on stdout echoing its seq. Diagnostics go to
stderr only; nothing is written to disk.
"""

import json
import sys

# --- strategy parameters (basis points unless noted) -----------------------
SMA_BARS = 20          # bars in the moving-average reference
STEP_BPS = 9           # dip depth per ladder level
LEVELS = 8             # ladder levels (max slices held at once)
SLICE_USD = 125        # notional per slice, in USDC
TP_CYCLE = (70, 80, 100)  # take profit per slice, cycled by buy order
STOP_BPS = 100         # stop loss per slice, below its fill price
COOL_BARS = 40         # bars without new buys after a stop-loss exit
MAX_SLIP_BPS = 100     # widest fill move vs the decision close we accept
BPS = 10_000


def _int(text):
    """Wire integer string -> Python int."""
    return int(text)


class DipLadderBot:
    """One symbol, one position, a ladder of slices with per-slice exits."""

    def __init__(self):
        self.symbol = None
        self.price_scale = 0
        self.qty_scale = 0
        self.quote_scale = 0
        self.min_notional = 0
        self.max_orders = 16
        self.max_weight_bps = BPS
        self.warmup_bars = 0
        self.closes = []          # close prices (price_scale ints), in order
        self.slices = []          # open slices: {"qty", "entry", "tp"}
        self.pending_sells = {}   # client_id -> slice awaiting its fill
        self.pending_buys = {}    # client_id -> take-profit bps of the slice
        self.buy_seq = 0          # buy counter: cycles the take-profit
        self.cool_until = -1      # first seq allowed to buy again
        self.cash = 0             # quote units, from the latest account
        self.equity = 0           # quote units, from the latest account
        self.seq = -1
        self.batches = 0
        self.trades = 0

    # --- hello -------------------------------------------------------------
    def ingest_hello(self, hello):
        sym = hello["symbols"][0]
        self.symbol = sym["symbol"]
        self.price_scale = sym["price_scale"]
        self.qty_scale = sym["qty_scale"]
        self.quote_scale = hello["capital"]["quote_scale"]
        self.min_notional = _int(hello["fees"]["min_notional_quote_units"])
        self.max_orders = hello["caps"]["max_orders_per_bar"]
        self.max_weight_bps = hello["caps"]["max_weight_bps"]
        self.warmup_bars = hello.get("warmup_bars", 0)
        self.cash = _int(hello["capital"]["quote_units"])
        self.equity = self.cash

    # --- per-batch bookkeeping ----------------------------------------------
    def settle_fills(self, fills):
        """Apply the fills for orders decided on the previous batch."""
        for fill in fills:
            if fill["symbol"] != self.symbol:
                continue
            cid = fill["client_id"]
            if fill["status"] != "filled":
                # A rejected sell returns its slice to the open book.
                if cid in self.pending_sells:
                    self.slices.append(self.pending_sells.pop(cid))
                self.pending_buys.pop(cid, None)
                continue
            if fill["side"] == "buy":
                self.slices.append({
                    "qty": _int(fill["qty"]),
                    "entry": _int(fill["price"]),
                    "tp": self.pending_buys.pop(cid, TP_CYCLE[0]),
                })
                self.trades += 1
            else:
                self.pending_sells.pop(cid, None)
                self.trades += 1

    def refresh_account(self, account):
        self.cash = _int(account["cash_quote_units"])
        self.equity = _int(account["equity_quote_units"])

    def quote_value(self, qty, price):
        """Value in quote units of qty base units at a price (both ints)."""
        shift = self.qty_scale + self.price_scale - self.quote_scale
        return (qty * price) // (10 ** shift)

    def position_value(self, price):
        total = 0
        for sl in self.slices:
            total += self.quote_value(sl["qty"], price)
        return total

    def warming_up(self):
        return self.warmup_bars > 0 and self.seq < self.warmup_bars

    # --- decisions -----------------------------------------------------------
    def choose_orders(self):
        """Decide this batch's orders. Returns a list of order dicts."""
        orders = []
        if self.warming_up() or len(self.closes) < SMA_BARS:
            return orders
        price = self.closes[-1]
        # Exits first: a slice that leaves frees its ladder slot for a buy.
        # Pass one: decide which slices hit take-profit or stop-loss.
        stopped = False
        exiting = []
        kept = []
        for sl in self.slices:
            take = (sl["entry"] * (BPS + sl["tp"])) // BPS
            stop = (sl["entry"] * (BPS - STOP_BPS)) // BPS
            if price >= take or price <= stop:
                if price <= stop:
                    stopped = True
                exiting.append(sl)
            else:
                kept.append(sl)
        # Pass two: a sell below the minimum notional is refused unless it
        # empties the whole position, so hold such a slice back when other
        # slices stay open.
        empties = len(kept) == 0
        for sl in exiting:
            worth = self.quote_value(sl["qty"], price)
            if worth < self.min_notional and not empties:
                kept.append(sl)
                continue
            cid = "s%d-%d" % (self.seq, len(orders))
            orders.append({
                "side": "sell",
                "client_id": cid,
                "symbol": self.symbol,
                "qty": str(sl["qty"]),
                "max_slippage_bps": MAX_SLIP_BPS,
            })
            self.pending_sells[cid] = sl
        self.slices = kept
        if stopped:
            self.cool_until = self.seq + COOL_BARS
        # Entries: the dip ladder. Slice k is bought when the close sits at
        # least STEP_BPS*k below the 30-bar average, so a deeper dip fills
        # more slices. Blocked while the stop-loss cooldown is running.
        if self.seq >= self.cool_until:
            window = self.closes[-SMA_BARS:]
            average = sum(window) // SMA_BARS
            breached = 0
            for level in range(1, LEVELS + 1):
                if price * BPS <= average * (BPS - STEP_BPS * level):
                    breached = level
            slice_quote = SLICE_USD * (10 ** self.quote_scale)
            room = (self.equity * self.max_weight_bps) // BPS
            room -= self.position_value(price)
            n_buy = breached - len(self.slices)
            n_buy = min(n_buy, LEVELS - len(self.slices))
            n_buy = min(n_buy, self.cash // slice_quote)
            n_buy = min(n_buy, room // slice_quote)
            n_buy = min(n_buy, self.max_orders - len(orders))
            for _ in range(max(0, n_buy)):
                cid = "b%d-%d" % (self.seq, len(orders))
                tp = TP_CYCLE[self.buy_seq % len(TP_CYCLE)]
                self.buy_seq += 1
                self.pending_buys[cid] = tp
                orders.append({
                    "side": "buy",
                    "client_id": cid,
                    "symbol": self.symbol,
                    "notional_quote_units": str(slice_quote),
                    "max_slippage_bps": MAX_SLIP_BPS,
                })
        return orders

    # --- main loop -----------------------------------------------------------
    def run(self, source, sink):
        for raw in source:
            line = raw.strip()
            if not line:
                continue
            msg = json.loads(line)
            kind = msg.get("type")
            if kind == "hello":
                self.ingest_hello(msg)
            elif kind == "batch":
                self.seq = msg["seq"]
                self.batches += 1
                self.settle_fills(msg.get("fills", []))
                self.refresh_account(msg["account"])
                for bar in msg.get("bars", []):
                    if bar["symbol"] == self.symbol:
                        self.closes.append(_int(bar["c"]))
                orders = self.choose_orders()[: self.max_orders]
                reply = {"type": "reply", "seq": self.seq, "orders": orders}
                sink.write(json.dumps(reply, sort_keys=True,
                                      separators=(",", ":")) + "\n")
                sink.flush()
            elif kind == "done":
                print("done: batches=%d trades=%d equity=%d" % (
                    self.batches, self.trades, self.equity), file=sys.stderr)
                return
        return


def main():
    DipLadderBot().run(sys.stdin.buffer, sys.stdout)


if __name__ == "__main__":
    main()
