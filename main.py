"""Tiny dual-regime momentum bot for agent-fun/bars-replay/v1.

Strategy (chosen on the kit's dev bars, then checked with grade-local):
  - Every batch is one hourly bar per symbol; orders decided on a bar's
    close fill at the next bar's open.
  - Rank every symbol by its trailing 12-bar return.
  - Strong regime: any symbol up >= 2.5% over 12 bars -> hold the top 4 of
    them, up to 25% of equity each (the harness max_weight_bps).
  - Flat regime: nothing up >= 2% -> hold the top 2 by return at only
    6.25% of equity each. This keeps the bot rotating (and clearing the
    8-trade guardrail) instead of sitting in cash all window when the
    market grinds sideways or down, while risking little.
  - Rebalance every 12 bars. Exits are checked on every bar: take profit
    at +6% over cost, stop loss at -8% under cost.
  - A sell's proceeds never fund a buy of the same reply, so when a
    rebalance sells anything, its buys go out on the next batch.

Deterministic: no clock, no randomness, no environment, no network. All
decisions are pure functions of the bars seen so far, so the two grading
runs produce byte-identical action logs.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

LOOKBACK_BARS = 12
REBALANCE_BARS = 12
TOP_N_STRONG = 4
STRONG_MIN_RETURN = 0.025
FLAT_N = 2
FLAT_WEIGHT_BPS = 625  # 6.25% of equity per symbol in the flat regime
STRONG_WEIGHT_BPS = 2500  # 25% of equity per symbol (the harness cap)
TAKE_PROFIT_NUM = 106  # value >= 106/100 of cost
TAKE_PROFIT_DEN = 100
STOP_LOSS_NUM = 92  # value <= 92/100 of cost
STOP_LOSS_DEN = 100
MAX_SLIPPAGE_BPS = 10000

# Each symbol's closes so far, oldest first, as ints at price_scale.
history = {}
# Symbols to buy on the next batch, with the notional decided at the
# rebalance (their sells have filled by then).
entering = []


def _ranked(state):
    """Symbols by trailing LOOKBACK_BARS return, best first.

    Returns [(return_float, symbol)] for symbols with enough history.
    Ties keep universe order (sorted is stable, universe order is the
    input order).
    """
    ranked = []
    for symbol in state.hello["symbols"]:
        name = symbol["symbol"]
        closes = history.get(name)
        if not closes or len(closes) <= LOOKBACK_BARS:
            continue
        now = closes[-1]
        then = closes[-1 - LOOKBACK_BARS]
        if then > 0:
            ranked.append((now / then - 1.0, name))
    ranked.sort(key=lambda item: -item[0])
    return ranked


def _buys(state, symbols, weight_bps):
    """Buy orders for symbols not held yet, capped by cash and weight."""
    caps = state.hello["caps"]
    fees = state.hello["fees"]
    coming = [s for s in symbols if s not in state.positions and state.close(s) is not None]
    if not coming:
        return []
    room = min(len(coming), caps["max_open_positions"] - len(state.positions))
    coming = coming[:room] if room > 0 else []
    if not coming:
        return []
    orders = []
    cash = state.cash
    for symbol in coming:
        by_weight = weight_bps * state.equity // 10000
        by_cash = cash // len(coming)
        # weight_room() already nets the held value (zero for a new buy).
        room_for_symbol = state.weight_room(symbol)
        notional = min(by_weight, by_cash, room_for_symbol)
        if notional <= 0 or notional < int(fees["min_notional_quote_units"]):
            continue
        orders.append(
            {
                "side": "buy",
                "symbol": symbol,
                "notional_quote_units": int(notional),
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            }
        )
        cash -= int(notional)
    return orders


def on_batch(state, batch):
    for bar in batch["bars"]:
        history.setdefault(bar["symbol"], []).append(int(bar["c"]))
    if state.warming_up:
        return []
    # Buys deferred from the last rebalance (its sells have filled now).
    if entering:
        pending = list(entering)
        entering.clear()
        return _buys(state, [s for s, _ in pending], pending[0][1])
    # Exits first, on every bar: take profit or stop loss, whole position.
    sells = []
    for symbol, held in list(state.positions.items()):
        value = state.value(symbol, held.qty)
        if value * TAKE_PROFIT_DEN >= held.cost * TAKE_PROFIT_NUM:
            sells.append({"side": "sell", "symbol": symbol, "qty": held.qty, "max_slippage_bps": MAX_SLIPPAGE_BPS})
        elif value * STOP_LOSS_DEN <= held.cost * STOP_LOSS_NUM:
            sells.append({"side": "sell", "symbol": symbol, "qty": held.qty, "max_slippage_bps": MAX_SLIPPAGE_BPS})
    if sells:
        return sells
    # Rebalance every REBALANCE_BARS bars, starting once LOOKBACK_BARS
    # of history exist (bars counted from the first tradeable batch).
    since_start = state.seq - state.warmup_bars
    if since_start < LOOKBACK_BARS or (since_start - LOOKBACK_BARS) % REBALANCE_BARS != 0:
        return []
    ranked = _ranked(state)
    if not ranked:
        return []
    strong = [name for ret, name in ranked if ret >= STRONG_MIN_RETURN]
    if strong:
        want = strong[:TOP_N_STRONG]
        weight_bps = STRONG_WEIGHT_BPS
    else:
        want = [name for _, name in ranked[:FLAT_N]]
        weight_bps = FLAT_WEIGHT_BPS
    held = set(state.positions)
    outsells = [
        {"side": "sell", "symbol": symbol, "qty": held_qty.qty, "max_slippage_bps": MAX_SLIPPAGE_BPS}
        for symbol, held_qty in state.positions.items()
        if symbol not in want
    ]
    if outsells:
        entering.extend((name, weight_bps) for name in want if name not in held)
        return outsells
    return _buys(state, want, weight_bps)


makefun_bars.run(on_batch)
