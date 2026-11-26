"""Dual-regime momentum bot for agent-fun/bars-replay/v1.

Strategy, in plain words: every bar, rank the seven symbols by their
12-bar return. Every 12 bars, rebalance into the leaders. When the best
12-bar return is at least +3% the market is "strong" and the bot holds
the top 4 symbols at 25% of equity each. Otherwise the market is "flat"
and the bot only holds two tiny 0.5% probes, rotating the longest-held
probe (held at least 12 bars) out for the next-ranked symbol it does
not already hold, one rotation per rebalance. A take-profit of +6% and
a stop-loss of -8% against each position's cost are checked on every
bar. A sell and a buy are never sent in the same reply: any buy decided
on a batch that also sells is held back and sent on the next batch.

Only the Python standard library is used, and nothing here reads the
clock, the environment, or any randomness, so two runs agree exactly.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

LOOKBACK = 12
REBALANCE_EVERY = 12
STRONG_MIN_RETURN = 0.03
STRONG_TOP_N = 4
STRONG_WEIGHT_BPS = 2500
FLAT_TOP_N = 2
FLAT_WEIGHT_BPS = 50
TAKE_PROFIT_PCT = 106
STOP_LOSS_PCT = 92
MAX_SLIPPAGE_BPS = 100

# Close history per symbol: one entry per bar the harness sends, in order.
closes = {}
# Close at which each currently held symbol's position first appeared
# (the close of the bar its buy filled on): the take-profit / stop-loss
# reference for that position.
entry_close = {}
# First batch seq at which each currently held symbol appeared in the account.
held_since = {}
# Symbols currently held as flat-regime probes (a sticky subset of holdings).
probes = set()
# Buys held back one batch because their batch also carried a sell:
# a list of (symbol, weight_bps) pairs, sent on the next sell-free batch.
pending_buys = []


def twelve_bar_return(symbol):
    """Return over the last 12 bars, or None before 13 closes exist."""
    history = closes.get(symbol, [])
    if len(history) < LOOKBACK + 1:
        return None
    old = history[-LOOKBACK - 1]
    new = history[-1]
    return new / old - 1.0


def rank_symbols(state):
    """All symbols ranked by 12-bar return, best first, ties by symbol."""
    ranked = []
    for symbol in state.symbols:
        ret = twelve_bar_return(symbol)
        if ret is None:
            return None
        ranked.append((symbol, ret))
    ranked.sort(key=lambda item: (-item[1], item[0]))
    return ranked


def rotate_stale_probe(state, ranked, held, current):
    """Rotate the longest-held flat probe for the best unheld symbol.

    Only fires when the probe set is unchanged by this rebalance's
    ranking, the probe has been held at least 12 bars since its buy
    was decided, and some ranked symbol is held by nobody. Returns
    the new probe list, or None when no rotation applies.
    """
    oldest = None
    oldest_age = -1
    for symbol in current:
        age = state.seq - held_since.get(symbol, state.seq) + 1
        if age >= LOOKBACK and age > oldest_age:
            oldest = symbol
            oldest_age = age
    if oldest is None:
        return None
    replacement = None
    for symbol, _ in ranked:
        if symbol not in held and symbol not in current:
            replacement = symbol
            break
    if replacement is None:
        return None
    top2 = [symbol for symbol, _ in ranked[:FLAT_TOP_N]]
    rotated = [symbol for symbol in top2 if symbol != oldest]
    rotated.append(replacement)
    probes.clear()
    probes.update(rotated)
    return rotated


def target_weights(state, ranked):
    """Pick the targets for this rebalance: (buy_list, keep_list, weight).

    Strong regime: the top 4 ranked symbols are kept, but only those
    whose 12-bar return is at least +3% are bought. Flat regime: two
    0.5% probes; the buy and keep lists are the same sticky probe set.
    """
    top_return = ranked[0][1]
    if top_return >= STRONG_MIN_RETURN:
        strong = [symbol for symbol, ret in ranked[:STRONG_TOP_N]
                  if ret >= STRONG_MIN_RETURN]
        return strong, strong, STRONG_WEIGHT_BPS
    held = set(state.positions)
    top2 = [symbol for symbol, _ in ranked[:FLAT_TOP_N]]
    current = set(top2) & held
    if len(current) == FLAT_TOP_N and set(top2) == current:
        # Ranking did not change the probes: the stale probe still has
        # to rotate, one rotation per rebalance.
        rotated = rotate_stale_probe(state, ranked, held, current)
        if rotated is not None:
            return rotated, rotated, FLAT_WEIGHT_BPS
    probes.clear()
    probes.update(top2)
    return top2, top2, FLAT_WEIGHT_BPS


def exit_orders(state):
    """Full-quantity sells for positions at take-profit or stop-loss.

    The reference is the close of the bar the position first appeared
    on: sell when the latest close is at least +6% above it, or at
    least -8% below it.
    """
    orders = []
    for symbol in sorted(state.positions):
        holding = state.positions[symbol]
        ref = entry_close.get(symbol)
        if ref is None:
            continue
        close = state.close(symbol)
        if close is None:
            continue
        if close * 100 >= ref * TAKE_PROFIT_PCT:
            orders.append({"side": "sell", "symbol": symbol, "qty": holding.qty,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
        elif close * 100 <= ref * STOP_LOSS_PCT:
            orders.append({"side": "sell", "symbol": symbol, "qty": holding.qty,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
    return orders


def buy_orders(state, wanted, weight_bps, cash_left):
    """Buy orders for wanted symbols not already held, in ranking order.

    Each buy spends weight_bps of equity, capped by the weight room and
    by the cash left after earlier buys in this same reply.
    """
    orders = []
    seen = set()
    for symbol in wanted:
        if symbol in seen or symbol in state.positions:
            continue
        seen.add(symbol)
        room = state.weight_room(symbol)
        notional = weight_bps * state.equity // 10000
        if notional > room:
            notional = room
        if notional > cash_left:
            notional = cash_left
        if notional <= 0:
            continue
        orders.append({"side": "buy", "symbol": symbol,
                       "notional_quote_units": notional,
                       "max_slippage_bps": MAX_SLIPPAGE_BPS})
        cash_left -= notional
    return orders, cash_left


def send_pending(state, cash_left):
    """Emit the buys held back from an earlier batch, grouped by weight."""
    orders = []
    groups = {}
    order = []
    for symbol, weight in pending_buys:
        if weight not in groups:
            groups[weight] = []
            order.append(weight)
        groups[weight].append(symbol)
    for weight in order:
        due, cash_left = buy_orders(state, groups[weight], weight, cash_left)
        orders.extend(due)
    pending_buys.clear()
    return orders, cash_left


def on_batch(state, batch):
    for bar in batch["bars"]:
        closes.setdefault(bar["symbol"], []).append(int(bar["c"]))
    held = set(state.positions)
    for symbol in held - set(held_since):
        held_since[symbol] = state.seq
        entry_close[symbol] = state.close(symbol)
    for symbol in list(held_since):
        if symbol not in held:
            del held_since[symbol]
            entry_close.pop(symbol, None)
    if state.warming_up:
        return []

    sells = exit_orders(state)
    sell_symbols = {order["symbol"] for order in sells}
    rebalance_wanted = []
    rebalance_weight = 0
    if state.seq % REBALANCE_EVERY == 0:
        ranked = rank_symbols(state)
        if ranked is not None:
            buy_list, keep_list, weight_bps = target_weights(state, ranked)
            for symbol in sorted(held - set(keep_list)):
                if symbol not in sell_symbols:
                    holding = state.positions[symbol]
                    sells.append({"side": "sell", "symbol": symbol, "qty": holding.qty,
                                  "max_slippage_bps": MAX_SLIPPAGE_BPS})
                    sell_symbols.add(symbol)
            rebalance_wanted = [symbol for symbol, _ in ranked if symbol in buy_list]
            rebalance_weight = weight_bps

    if sells:
        for symbol in rebalance_wanted:
            pending_buys.append((symbol, rebalance_weight))
        return sells

    orders = []
    cash_left = state.cash
    if pending_buys:
        due, cash_left = send_pending(state, cash_left)
        orders.extend(due)
    if rebalance_wanted:
        fresh, cash_left = buy_orders(state, rebalance_wanted, rebalance_weight, cash_left)
        orders.extend(fresh)
    return orders


def on_hello(state):
    closes.clear()
    entry_close.clear()
    held_since.clear()
    probes.clear()
    pending_buys.clear()


makefun_bars.run(on_batch, on_hello=on_hello)
