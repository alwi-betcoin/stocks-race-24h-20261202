"""Reefline Stocks — a four-stock drift core with scheduled rebalancing.

Entry for the make.fun competition "stocks-race-24h-20261202-0400"
(agent-fun/bars-replay/v1, Python 3.13, standard library only).

The bot speaks the bars replay protocol through the kit shim vendored at
vendor/makefun_bars.py.  All strategy logic lives in on_batch below.

Design, in one paragraph: on the first tradeable batch the bot builds a
core position in all four xStocks, tilted harder toward TSLAX (the name
that actually moved on the dev window), then NVDAX, and lighter in the
two near-flat index trackers (QQQX, SPYX).  There is no short-term
mean-reversion sleeve: an earlier 1-minute version lost money on the
dev window because a full round trip costs about 42 bps while its win
rate was too low to pay for it.  Instead, trade count is kept above the race's
20-trade guardrail by scheduled rebalancing: on tradeable bars 240,
360, ..., 1320 (every 120 bars from bar 240) the bot makes one
exposure-neutral rotation, selling 33 USDC of the name furthest above
its core target and buying 33 USDC of the name furthest below it, out
of the cash on hand at decision time.  A per-symbol catastrophic stop
sells a name whole once it sits 400 bps under its cost basis, and a
stopped name is only rebuilt after at least 60 bars and a
non-negative trailing 60-bar return.  Every decision is integer
arithmetic on the closes the bot has seen: no clock, no randomness, no
environment, so two runs on the same bars answer byte for byte the
same.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bars

# ---------------------------------------------------------------------------
# Strategy constants (all money in quote units: 1 USDC = 1_000_000 units).
# ---------------------------------------------------------------------------

USDC = 1_000_000

#: Every order carries this max slippage, in bps, measured from the
#: latest close.  It comfortably covers the 5 bps modelled slippage plus
#: the small constant-product impact of our sizes on these deep pools.
MAX_SLIPPAGE_BPS = 100

#: The venue refuses a buy (or a non-emptying sell) under 1 USDC.
MIN_NOTIONAL = 1 * USDC

#: Core targets: the value, at the latest close, that each symbol's
#: position is built up to on the first tradeable batches.  The tilt
#: follows the dev window's drift and the core-only grade: TSLAX drifted
#: most and carries the largest slice, then NVDAX, while QQQX and SPYX
#: barely moved, so they get the smaller slices.  The four targets sum
#: to 940 USDC of the 1,000 USDC start, leaving a cash buffer of about
#: 60 USDC that funds the buy leg of each scheduled rotation without
#: touching the core.
CORE_TARGET = {
    "TSLAX": 420 * USDC,
    "NVDAX": 300 * USDC,
    "QQQX": 160 * USDC,
    "SPYX": 60 * USDC,
}

#: Fixed iteration order, so replies are deterministic.
SYMBOLS = ("TSLAX", "NVDAX", "QQQX", "SPYX")

#: A core position counts as built once it is within this much of target;
#: partial fills are topped up on later batches until then.
CORE_TOLERANCE = 2 * USDC

#: Scheduled rebalancing: on tradeable bars 240, 360, ..., 1320 (every
#: REBALANCE_INTERVAL_BARS starting at REBALANCE_FIRST_BAR, up to and
#: including REBALANCE_LAST_BAR) the bot makes exactly one rotation.
#: Ten rotations at two trades each, plus the roughly five core fills,
#: lands near 25 trades — above the race's 20-trade guardrail — at a
#: fraction of the old short-term sleeve's cost, because each rotation is
#: small, infrequent and exposure-neutral.
REBALANCE_FIRST_BAR = 240
REBALANCE_INTERVAL_BARS = 120
REBALANCE_LAST_BAR = 1320

#: One rotation moves this much value out of the sell leg and into the
#: buy leg.
REBALANCE_SIZE = 33 * USDC

#: If the largest deviation from target is below this, the book is
#: already balanced and the rotation instead runs between the two big
#: single names (see _rotation_pair), so the scheduled rotation still
#: happens.
REBALANCE_MIN_DEVIATION = 5 * USDC

#: A rotation sell may not leave the sold name worth less than this.
REBALANCE_MIN_REMAINING = 25 * USDC

#: No fresh order for a symbol until this many bars have passed since
#: its last fill of ours.
COOLDOWN_BARS = 2

#: Catastrophic stop, per symbol: when a position's value at the latest
#: close falls to this many bps below its cost basis (the shim's Holding
#: cost, fees included), the whole position is sold and the symbol is
#: marked stopped.  400 bps sits far outside these names' ordinary
#: bar-to-bar noise yet far inside the race's 25% drawdown guardrail.
STOP_LOSS_BPS = 400

#: A stopped symbol may be rebuilt toward its core target once at least
#: this many bars have passed since the stop and its trailing return
#: over the same span is no longer negative.
REENTRY_MIN_BARS = 60
REENTRY_TRAIL_BARS = 60

# ---------------------------------------------------------------------------
# Bot state.  Everything here is a deterministic function of the hello,
# the batches and the fills the harness has sent: nothing else is read.
# ---------------------------------------------------------------------------

#: symbol -> list of closes (ints, price scale), one per bar seen.
_closes = {symbol: [] for symbol in SYMBOLS}

#: symbol -> seq of the batch that reported our latest fill in it.
_last_fill_seq = {}

#: Number of tradeable (non-warmup) batches answered so far; the
#: scheduled-rebalancing clock.  Bar 1 is the first tradeable batch.
_tradeable_bars = [0]

#: symbol -> seq of the batch that reported the stop fill that emptied
#: it.  Presence in this dict is the "stopped" mark itself.
_stop_seq = {}

#: client_id -> (symbol, kind) for orders we have sent and not yet seen
#: resolved in a batch's fills.  kind is "core", "rotation_sell",
#: "rotation_buy" or "stop_sell".
_pending = {}

#: Running counter for our own client ids; the shim would assign its own,
#: but naming ours lets the fills be matched back to their purpose.
_order_counter = [0]


def _next_client_id():
    _order_counter[0] += 1
    return "r%d" % _order_counter[0]


def _record_fills(state, batch):
    """Fold this batch's fills into the bookkeeping.

    The account itself (cash, positions, cost basis) is already current
    in ``state`` thanks to the shim; what we track here is intent: which
    of our orders filled, so cooldowns and the stopped marks follow our
    own trades and nothing else.  Harness closes (client ids starting
    with "_") are not ours and are ignored.
    """
    for fill in batch.get("fills", []):
        client_id = fill.get("client_id", "")
        if client_id.startswith("_"):
            continue
        known = _pending.pop(client_id, None)
        if fill.get("status") != "filled":
            continue
        symbol = fill.get("symbol")
        if symbol not in _closes:
            continue
        _last_fill_seq[symbol] = state.seq
        if known is None:
            continue
        kind = known[1]
        if kind == "stop_sell":
            _stop_seq[symbol] = state.seq


def _record_closes(batch):
    """Append this batch's closes to each present symbol's history.

    A symbol absent from the batch has no bar this minute: its history
    simply does not grow, and no logic below will trade it this reply.
    """
    for bar in batch.get("bars", []):
        symbol = bar.get("symbol")
        if symbol in _closes:
            _closes[symbol].append(int(bar["c"]))


def _trailing_return_bps(symbol, bars_back):
    """Trailing return in integer bps over the last ``bars_back`` bars.

    (close_now * 10000) // close_then - 10000, or None when the history
    is too short or the old close is unusable.
    """
    history = _closes[symbol]
    if len(history) <= bars_back:
        return None
    then = history[-1 - bars_back]
    if then <= 0:
        return None
    return history[-1] * 10000 // then - 10000


def _in_cooldown(symbol, seq):
    last = _last_fill_seq.get(symbol)
    return last is not None and seq - last < COOLDOWN_BARS


def _position_value(state, symbol):
    held = state.positions.get(symbol)
    if held is None:
        return 0
    return state.value(symbol, held.qty)


def _buy(state, orders, symbol, spend, kind, cash_left):
    """Append a buy of ``spend`` quote units if every cap allows it.

    The spend is clipped to the cash still uncommitted in this reply
    (sells in the same reply never fund buys) and to the room left under
    the 50%-of-equity position cap at the latest close.  Returns the
    cash left after the order (unchanged when no order was appended).
    """
    if spend > cash_left:
        spend = cash_left
    room = state.weight_room(symbol)
    if spend > room:
        spend = room
    if spend < MIN_NOTIONAL:
        return cash_left
    client_id = _next_client_id()
    _pending[client_id] = (symbol, kind)
    orders.append(
        {
            "side": "buy",
            "client_id": client_id,
            "symbol": symbol,
            "notional_quote_units": spend,
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }
    )
    return cash_left - spend


def _sell_value(state, orders, symbol, value_units, kind):
    """Append a sell worth about ``value_units`` at the latest close.

    The quantity is the held quantity scaled by the share of the
    position's current value being sold, in integer arithmetic.  Returns
    True when an order was appended.
    """
    held = state.positions.get(symbol)
    if held is None or held.qty <= 0:
        return False
    position_value = state.value(symbol, held.qty)
    if position_value <= 0:
        return False
    qty = held.qty * value_units // position_value
    if qty <= 0:
        return False
    if qty > held.qty:
        qty = held.qty
    client_id = _next_client_id()
    _pending[client_id] = (symbol, kind)
    orders.append(
        {
            "side": "sell",
            "client_id": client_id,
            "symbol": symbol,
            "qty": qty,
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }
    )
    return True


def _is_rebalance_bar(tradeable_bar):
    """True on tradeable bars 240, 360, ..., 1320."""
    if tradeable_bar < REBALANCE_FIRST_BAR or tradeable_bar > REBALANCE_LAST_BAR:
        return False
    return (tradeable_bar - REBALANCE_FIRST_BAR) % REBALANCE_INTERVAL_BARS == 0


def _rotation_pair(state, present, busy, cash_left):
    """Pick this rotation's (sell, buy) symbols, or None to skip it.

    Candidates are restricted to symbols with a bar in this batch.
    Normally the sell leg is the largest positive deviation from core
    target (position value at the latest close minus target) and the
    buy leg the largest negative deviation.  When the largest deviation
    is under REBALANCE_MIN_DEVIATION the book is already balanced, so
    the pair is instead the larger of TSLAX/NVDAX by position value
    (sell) and the smaller of the two (buy), and the rotation still
    happens.  A leg is feasible only when its symbol is not busy, not
    stopped, not in cooldown, and — for the sell — selling
    REBALANCE_SIZE still leaves at least REBALANCE_MIN_REMAINING of
    position value, and — for the buy — the 50%-of-equity cap leaves at
    least MIN_NOTIONAL of room and the cash on hand at decision time
    (cash_left, before any sell in this reply) covers at least
    MIN_NOTIONAL.  Candidates are tried in order until a feasible pair
    is found; if none is feasible the rotation is skipped safely.
    """
    candidates = [
        symbol
        for symbol in SYMBOLS
        if symbol in present and symbol not in busy
    ]
    if len(candidates) < 2:
        return None
    values = {symbol: _position_value(state, symbol) for symbol in candidates}
    deviations = {
        symbol: values[symbol] - CORE_TARGET[symbol] for symbol in candidates
    }

    def sell_feasible(symbol):
        if symbol in _stop_seq or _in_cooldown(symbol, state.seq):
            return False
        return values[symbol] - REBALANCE_SIZE >= REBALANCE_MIN_REMAINING

    def buy_feasible(symbol):
        if symbol in _stop_seq or _in_cooldown(symbol, state.seq):
            return False
        if cash_left < MIN_NOTIONAL:
            return False
        return state.weight_room(symbol) >= MIN_NOTIONAL

    by_deviation_desc = sorted(
        candidates, key=lambda s: (-deviations[s], SYMBOLS.index(s))
    )
    by_deviation_asc = sorted(
        candidates, key=lambda s: (deviations[s], SYMBOLS.index(s))
    )

    if deviations[by_deviation_desc[0]] < REBALANCE_MIN_DEVIATION:
        # Balanced book: rotate between the two big single names, the
        # larger holding (by position value) selling to the smaller.
        pair_names = [s for s in ("TSLAX", "NVDAX") if s in candidates]
        if len(pair_names) == 2:
            pair_names.sort(key=lambda s: (-values[s], SYMBOLS.index(s)))
            sell_order = pair_names + [
                s for s in by_deviation_desc if s not in pair_names
            ]
            buy_order = list(reversed(pair_names)) + [
                s for s in by_deviation_asc if s not in pair_names
            ]
        else:
            sell_order = by_deviation_desc
            buy_order = by_deviation_asc
    else:
        sell_order = by_deviation_desc
        buy_order = by_deviation_asc

    for sell_symbol in sell_order:
        if not sell_feasible(sell_symbol):
            continue
        for buy_symbol in buy_order:
            if buy_symbol == sell_symbol:
                continue
            if buy_feasible(buy_symbol):
                return (sell_symbol, buy_symbol)
    return None


def on_batch(state, batch):
    """Decide this batch's orders: stops, scheduled rotation, then core."""
    _record_fills(state, batch)
    _record_closes(batch)

    if state.warming_up:
        # Warm-up bars build history only; any order would be rejected.
        return []

    _tradeable_bars[0] += 1

    present = {bar.get("symbol") for bar in batch.get("bars", [])}
    orders = []
    cash_left = state.cash
    busy = set()  # symbols already given an order in this reply

    # --- Catastrophic stops: a position at or beyond STOP_LOSS_BPS
    # under its cost basis is sold whole, before anything else trades.
    # The stop fill itself marks the symbol stopped (see _record_fills);
    # a sell that empties the position is exempt from the minimum
    # notional, so this fires whatever the position is still worth.
    for symbol in SYMBOLS:
        if symbol not in present or symbol in _stop_seq:
            continue
        held = state.positions.get(symbol)
        if held is None or held.qty <= 0 or held.cost <= 0:
            continue
        position_value = state.value(symbol, held.qty)
        if position_value * 10000 > held.cost * (10000 - STOP_LOSS_BPS):
            continue
        if _sell_value(state, orders, symbol, position_value, "stop_sell"):
            busy.add(symbol)

    # --- Scheduled rebalancing: on a rebalance bar, exactly one
    # rotation — sell REBALANCE_SIZE of the chosen sell leg, then buy
    # min(REBALANCE_SIZE, cash on hand at decision time) into the chosen
    # buy leg.  cash_left here is still the cash before this reply's
    # orders, so the sell in this same reply never funds the buy; the
    # buy is clipped further by _buy to the 50%-of-equity cap room.
    # Both legs are marked busy, so the core below leaves them alone
    # this reply.  If no feasible pair exists, the rotation is skipped.
    if _is_rebalance_bar(_tradeable_bars[0]):
        pair = _rotation_pair(state, present, busy, cash_left)
        if pair is not None:
            sell_symbol, buy_symbol = pair
            if _sell_value(state, orders, sell_symbol, REBALANCE_SIZE, "rotation_sell"):
                busy.add(sell_symbol)
                spend = REBALANCE_SIZE
                if spend > cash_left:
                    spend = cash_left
                before = cash_left
                cash_left = _buy(
                    state, orders, buy_symbol, spend, "rotation_buy", cash_left
                )
                if cash_left != before:
                    busy.add(buy_symbol)

    # --- Core: build (and top up) every name toward its target.
    for symbol in SYMBOLS:
        if symbol not in present or symbol in busy:
            continue
        if symbol in _stop_seq:
            # Re-entry discipline: a stopped name stays in cash until
            # enough bars have passed and its trailing return over the
            # re-entry span is no longer negative; only then is the
            # mark cleared and the core rebuilt below, as usual.
            if state.seq - _stop_seq[symbol] < REENTRY_MIN_BARS:
                continue
            trend = _trailing_return_bps(symbol, REENTRY_TRAIL_BARS)
            if trend is None or trend < 0:
                continue
            del _stop_seq[symbol]
        if _in_cooldown(symbol, state.seq):
            continue
        need = CORE_TARGET[symbol] - CORE_TOLERANCE - _position_value(state, symbol)
        if need < MIN_NOTIONAL:
            continue
        before = cash_left
        cash_left = _buy(state, orders, symbol, need + CORE_TOLERANCE, "core", cash_left)
        if cash_left != before:
            busy.add(symbol)

    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
