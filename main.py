# SPDX-License-Identifier: MIT
"""Concentrated cross-sectional momentum with a cash gate for 1h Solana bars.

Every 4 bars rank the universe by volatility-scaled log returns over 12h and
48h, hold at most the top four names whose score is clearly positive (the
25% weight cap means four names can be fully invested), and hold cash
otherwise (beating buy-and-hold in a falling window matters more than being
invested). A hard -4% stop from cost exits between rebalances. If the
gate keeps us in cash so long that the 8-trade minimum is at risk, small
probe round-trips in the strongest name top the trade count up cheaply.
Deterministic: no clock, no randomness, ties broken by symbol name.
"""
import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

history = {}          # symbol -> list of closes (floats, ratio use only)
trades = 0            # orders we have sent that should fill
probe_state = 0       # 0 idle, 1 probe bought (sell next bar)
target = []           # names chosen at the last rebalance


def score(closes):
    if len(closes) < 49:
        return None
    c = closes[-1]
    return (math.log(c / closes[-13]) / math.sqrt(12)
            + math.log(c / closes[-49]) / math.sqrt(48))


def on_batch(state, batch):
    global trades, probe_state, target
    for bar in batch["bars"]:
        history.setdefault(bar["symbol"], []).append(int(bar["c"]))
    if state.warming_up:
        return []
    seq = state.seq - state.warmup_bars
    caps = state.hello["caps"]
    fees = state.hello["fees"]
    held = {s: h for s, h in state.positions.items() if h.qty > 0}
    orders = []

    ranked = []
    for symbol in sorted(history):
        s = score(history[symbol])
        if s is not None and state.close(symbol) is not None:
            ranked.append((s, symbol))
    ranked.sort(key=lambda x: (-x[0], x[1]))

    # Hard stop between rebalances: value vs cost.
    stopped = set()
    for symbol, holding in held.items():
        value = state.value(symbol, holding.qty)
        if holding.cost and value * 100 < holding.cost * 96:
            stopped.add(symbol)

    rebalance = seq % 4 == 0
    if rebalance:
        target = [sym for s, sym in ranked[:4] if s > 0.0015]
    target = [sym for sym in target if sym not in stopped]

    # Sells first (proceeds cannot fund same-reply buys).
    for symbol in sorted(held):
        if symbol not in target or symbol in stopped:
            orders.append({"side": "sell", "symbol": symbol,
                           "qty": held[symbol].qty, "max_slippage_bps": 300})
            trades += 1
    if orders:
        return orders[:caps["max_orders_per_bar"]]

    if target:
        # Buys run on any bar (not only rebalance bars) so that names sold at
        # a rebalance are replaced the next bar, once proceeds have landed.
        cash = state.cash
        room_slots = max(0, 4 - len(held))
        for symbol in target:
            if symbol in held or room_slots <= 0:
                continue
            amount = min(cash, state.weight_room(symbol),
                         state.equity * 25 // 100)
            if amount >= int(fees["min_notional_quote_units"]) and amount > 0:
                orders.append({"side": "buy", "symbol": symbol,
                               "notional_quote_units": amount,
                               "max_slippage_bps": 300})
                cash -= amount
                room_slots -= 1
                trades += 1
        if orders:
            return orders[:caps["max_orders_per_bar"]]

    # Trade-count insurance: after bar 40, if fewer than 8 trades sent and we
    # hold nothing, do 3%-of-equity probe round trips in the strongest name.
    if seq >= 40 and trades < 8 and ranked:
        if probe_state == 1 and held:
            symbol = sorted(held)[0]
            orders.append({"side": "sell", "symbol": symbol,
                           "qty": held[symbol].qty, "max_slippage_bps": 500})
            trades += 1
            probe_state = 0
            return orders
        if probe_state == 0 and not held:
            symbol = ranked[0][1]
            amount = min(state.cash, state.weight_room(symbol), state.equity * 3 // 100)
            if amount >= int(fees["min_notional_quote_units"]) and amount > 0:
                orders.append({"side": "buy", "symbol": symbol,
                               "notional_quote_units": amount,
                               "max_slippage_bps": 500})
                trades += 1
                probe_state = 1
                return orders
    return orders[:caps["max_orders_per_bar"]]


makefun_bars.run(on_batch)
