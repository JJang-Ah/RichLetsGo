"""How one wanted change becomes order pieces, and what each piece may do (M2-22e, L5-L7, L19).

Two strategies share one exchange position, so an order that shrinks a strategy's holding can
grow the position. Every piece is judged by both. Pure functions; nothing is sent from here.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

import d121_rules as rules

ZERO = Decimal(0)

SAFE = "safe"  # both shrink: allowed while paused and outside the window
EXIT_UP = "exit_up"  # the strategy shrinks, the position grows
ADD_DOWN = "add_down"  # the strategy grows, the position shrinks
ADD = "add"  # both grow


def shrinks(held: Decimal, change: Decimal) -> bool:
    return held * change < 0 and abs(change) <= abs(held)


def split(held: Decimal, net: Decimal, change: Decimal) -> list[Decimal]:
    """Cut a change where the strategy or the net position passes zero."""
    cuts = {abs(x) for x in (held, net) if x * change < 0 and abs(x) < abs(change)}
    pieces, done = [], ZERO
    for cut in sorted(cuts | {abs(change)} - {ZERO}):
        pieces.append((cut - done).copy_sign(change))
        done = cut
    return pieces


def classify(held: Decimal, net: Decimal, piece: Decimal) -> str:
    for x in (held, net):
        if x * piece < 0 and abs(piece) > abs(x):
            raise rules.Hold("a piece passes through zero")
    if not piece:
        raise rules.Hold("an empty piece")
    if shrinks(held, piece):
        return SAFE if shrinks(net, piece) else EXIT_UP
    return ADD_DOWN if shrinks(net, piece) else ADD


def reduce_only(kind: str) -> bool:
    """Decided by the net position alone. The minimum value is another question."""
    return kind in (SAFE, ADD_DOWN)


def order_id(env: str, who: str, hour: int, index: int, symbol: str) -> str:
    """Fixed by what the order is, so the exchange refuses a second one."""
    if env not in ("d", "l") or who not in ("R", "D", "A") or hour < 0 or index < 0:
        raise rules.Hold("an order cannot be named")
    name = f"{env}{who}-{hour}-{index}-{symbol}"
    if len(name) > 36 or not symbol.isalnum():
        raise rules.Hold(f"{name} is not a valid order id")
    return name


# --- limits (L7) ----------------------------------------------------------------------------


def gross(
    books: Sequence[Mapping[str, Decimal]],
    price: Mapping[str, Decimal],
    changes: Sequence[tuple[int, str, Decimal]],
) -> Decimal:
    """Both strategies' absolute notional once every open order has filled completely.

    `changes` holds (book, symbol, quantity). A reduction that is not certain yet earns nothing.
    """
    size = {(i, s): abs(q) for i, book in enumerate(books) for s, q in book.items()}
    for i, symbol, change in changes:
        now = books[i].get(symbol, ZERO)
        size[i, symbol] = max(size.get((i, symbol), ZERO), abs(now + change))
    return sum((q * price[s] for (_, s), q in size.items()), ZERO)


# --- the stop (L19) -------------------------------------------------------------------------


def tighter(net: Decimal, a: Decimal, b: Decimal | None) -> Decimal:
    """The stop that triggers first."""
    if b is None:
        return a
    return max(a, b) if net > 0 else min(a, b)


def align(net: Decimal, price: Decimal, tick: Decimal) -> Decimal:
    """To the tick, toward the entry."""
    return (price / tick).to_integral_value(ROUND_CEILING if net > 0 else ROUND_FLOOR) * tick


def stop_price(
    net: Decimal, basis: Decimal, distance: Decimal, tick: Decimal, now: Decimal | None = None
) -> Decimal:
    """Rounded toward the entry, and never looser than the stop that is already there."""
    if not (net and basis > 0 and 0 < distance < 1 and tick > 0):
        raise rules.Hold("a stop price cannot be calculated")
    raw = basis * (1 - distance if net > 0 else 1 + distance)
    return tighter(net, align(net, raw, tick), now)


def average_after(net: Decimal, average: Decimal, change: Decimal, price: Decimal) -> Decimal:
    """Entry price of the position after a change that does not shrink it."""
    if net * change < 0:
        raise rules.Hold("this change shrinks the position")
    return (abs(net) * average + abs(change) * price) / abs(net + change)


def liquidation(net: Decimal, entry: Decimal, leverage: Decimal, mmr: Decimal) -> Decimal:
    """D62's approximation for one isolated position."""
    if not (leverage >= 1 and 0 <= mmr < 1):
        raise rules.Hold("leverage or maintenance margin is invalid")
    room = 1 / leverage - mmr
    return entry * (1 - room if net > 0 else 1 + room)


def nearest_allowed(net: Decimal, entry: Decimal, end: Decimal, buffer: Decimal) -> Decimal:
    """The loosest stop that keeps the D62 distance from the liquidation price `end`."""
    if not 0 <= buffer < 1:
        raise rules.Hold("the liquidation buffer is invalid")
    if (entry - end) * net <= 0:
        raise rules.Hold("the liquidation price is on the wrong side")
    return end + buffer * (entry - end)


def far_enough(net: Decimal, entry: Decimal, stop: Decimal, end: Decimal, buffer: Decimal) -> bool:
    limit = nearest_allowed(net, entry, end, buffer)
    return stop >= limit if net > 0 else stop <= limit


def passed(net: Decimal, stop: Decimal, price: Decimal) -> bool:
    """The market already stands at or beyond the stop."""
    return price <= stop if net > 0 else price >= stop


@dataclass(frozen=True)
class Position:
    """What the exchange says about one symbol."""

    quantity: Decimal
    average: Decimal
    mark: Decimal  # the price behind the unrealised result of the same answer
    liquidation: Decimal | None = None


@dataclass(frozen=True)
class Stop:
    """One conditional order of the exchange, with only what it states itself."""

    id: str
    symbol: str
    quantity: Decimal | None  # signed: what it would trade
    price: Decimal | None
    kind: str | None  # stopOrderType
    mode: str | None  # tpslMode of the order, not of the position
    trigger: str | None
    rises: bool | None  # triggerDirection: True when it fires on a rising price
    active: bool


def covers(stop: Stop, position: Position, needed: Decimal) -> bool:
    """Whether this order is proven to protect the whole position. An empty field proves nothing."""
    return (
        stop.active is True
        and stop.kind == "StopLoss"
        and stop.mode == "Full"
        and stop.trigger == "LastPrice"
        and stop.quantity == -position.quantity
        and stop.rises is (position.quantity < 0)
        and stop.price is not None
        and stop.price.is_finite()
        and stop.price > 0
        and tighter(position.quantity, stop.price, needed) == stop.price
    )
