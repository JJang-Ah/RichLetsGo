"""Two books behind one exchange position, rebuilt from what really happened (M2-22e, L20, L25).

The journal keeps every execution, settlement and account event once. The books are always
calculated from it in the exchange's order, so a repeated, late or disordered message and a
restart give the same result. Nothing is ever set to zero to make a sum fit.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import ROUND_DOWN, Decimal

import d121_live_orders as pieces
import d121_rules as rules

ZERO = Decimal(0)
STRATEGIES = ("R", "D")
LOOSE = "?"  # fills of an account event that is still open
STOP, EMERGENCY, CLEAN = "stop", "emergency", "clean"


@dataclass(frozen=True)
class Fill:
    id: str
    seq: int  # the exchange's own order of fills
    at: int  # ms
    symbol: str
    order: str
    quantity: Decimal  # signed
    price: Decimal
    fee: Decimal


@dataclass(frozen=True)
class Funding:
    id: str
    at: int
    symbol: str
    rate: Decimal
    mark: Decimal
    amount: Decimal | None  # what the exchange paid; None when it had no position


@dataclass
class Event:
    """A stop, an emergency reduction or a clean-up: it belongs to the account, not a strategy."""

    id: str
    symbol: str
    kind: str
    orders: dict[str, str] = field(default_factory=dict)  # order id -> stop, emergency or clean
    closed: int | None = None  # the last fill it includes
    at: int = 0  # when it was settled
    mark: Decimal | None = None  # only for a clean-up without any external fill
    revision: int = 0


@dataclass
class Book:
    cash: Decimal
    quantity: dict[str, Decimal] = field(default_factory=dict)
    average: dict[str, Decimal] = field(default_factory=dict)
    fees: Decimal = ZERO
    funding: Decimal = ZERO

    def trade(self, symbol: str, change: Decimal, price: Decimal, fee: Decimal = ZERO) -> None:
        self.cash -= change * price + fee
        self.fees += fee
        old = self.quantity.get(symbol, ZERO)
        move(self.quantity, self.average, symbol, old, change, price)

    def wallet(self) -> Decimal:
        """Money without the unrealised result."""
        return self.cash + sum((q * self.average[s] for s, q in self.quantity.items()), ZERO)

    def equity(self, marks: Mapping[str, Decimal]) -> Decimal:
        if any(s not in marks for s in self.quantity):
            raise rules.Hold("a holding has no price")
        return self.cash + sum((q * marks[s] for s, q in self.quantity.items()), ZERO)


def move(
    quantity: dict[str, Decimal],
    average: dict[str, Decimal],
    symbol: str,
    old: Decimal,
    change: Decimal,
    price: Decimal,
) -> None:
    """Average entry price: moved by additions, kept by reductions, new after a turn."""
    new = old + change
    if not new:
        quantity.pop(symbol, None)
        average.pop(symbol, None)
        return
    if old * change >= 0:
        average[symbol] = (old * average.get(symbol, ZERO) + change * price) / new
    elif old * new < 0:
        average[symbol] = price
    quantity[symbol] = new


@dataclass
class Books:
    side: dict[str, Book]
    net: dict[str, Decimal] = field(default_factory=dict)
    average: dict[str, Decimal] = field(default_factory=dict)  # entry price of the net position
    problems: list[str] = field(default_factory=list)

    def held(self, name: str, symbol: str) -> Decimal:
        return self.side[name].quantity.get(symbol, ZERO)

    def position(self, symbol: str) -> Decimal:
        return self.net.get(symbol, ZERO)

    def equity(self, marks: Mapping[str, Decimal]) -> Decimal:
        return sum((b.equity(marks) for b in self.side.values()), ZERO)

    def wallet(self, averages: Mapping[str, Decimal] | None = None) -> Decimal:
        """What the futures wallet should hold. The cash of a book is not a wallet balance."""
        prices = self.average if averages is None else averages
        if any(s not in prices for s in self.net):
            raise rules.Hold("a position has no entry price")
        cash = sum((b.cash for b in self.side.values()), ZERO)
        return cash + sum((q * prices[s] for s, q in self.net.items()), ZERO)

    def symbols(self) -> list[str]:
        return sorted({s for b in self.side.values() for s in b.quantity} | set(self.net))


@dataclass
class Journal:
    capital: Decimal
    rounding: Decimal  # largest difference the exchange's rounding can make in one settlement
    fills: dict[str, Fill] = field(default_factory=dict)
    fundings: dict[str, Funding] = field(default_factory=dict)
    owners: dict[str, str] = field(default_factory=dict)  # order id -> strategy or event id
    events: dict[str, Event] = field(default_factory=dict)
    steps: dict[str, Decimal] = field(default_factory=dict)  # quantity step of a symbol

    def __post_init__(self) -> None:
        self._by_order: dict[str, list[Fill]] = {}
        for fill in self.fills.values():
            self._by_order.setdefault(fill.order, []).append(fill)

    # recording

    def own(self, order: str, owner: str, kind: str = "") -> None:
        if self.owners.get(order, owner) != owner:
            raise rules.Hold(f"{order} already belongs to {self.owners[order]}")
        if owner not in STRATEGIES:
            self.events[owner].orders[order] = kind
        self.owners[order] = owner

    def add_fill(self, fill: Fill) -> bool:
        """Keep an execution once. One of an unknown order is refused, not shared out (L17)."""
        old = self.fills.get(fill.id)
        if old is not None:
            if old != fill:
                raise rules.Hold(f"execution {fill.id} came back with other contents")
            return False
        if fill.order not in self.owners:
            raise rules.Hold(f"execution {fill.id} belongs to no order of ours")
        owner = self.owners[fill.order]
        if owner in self.events and self.events[owner].symbol != fill.symbol:
            raise rules.Hold(f"execution {fill.id} names another contract than its order")
        if not (fill.quantity and fill.price > 0):
            raise rules.Hold(f"execution {fill.id} is invalid")
        self.fills[fill.id] = fill
        self._by_order.setdefault(fill.order, []).append(fill)
        for event in self.events.values():
            late = event.closed is not None and fill.seq <= event.closed
            if event.symbol == fill.symbol and (late or event.id == owner):
                self.reopen(event)
        return True

    def add_funding(self, funding: Funding) -> bool:
        old = self.fundings.get(funding.id)
        if old is not None:
            if old != funding:
                raise rules.Hold(f"settlement {funding.id} came back with other contents")
            return False
        if not (abs(funding.rate) < 1 and funding.mark > 0):
            raise rules.Hold(f"settlement {funding.id} is invalid")
        self.fundings[funding.id] = funding
        return True

    def filled(self, order: str) -> Decimal:
        return sum((f.quantity for f in self._by_order.get(order, ())), ZERO)

    # events

    def open_event(self, symbol: str) -> Event | None:
        return next(
            (e for e in self.events.values() if e.symbol == symbol and e.closed is None), None
        )

    def begin(self, symbol: str, kind: str) -> Event:
        """The open event of a symbol, or a new one. There is never a second one beside it."""
        event = self.open_event(symbol)
        if event is None:
            event = Event(f"{symbol}#{len(self.events)}", symbol, kind)
            self.events[event.id] = event
        return event

    def event_fills(self, event: Event) -> list[Fill]:
        return [f for order in event.orders for f in self._by_order.get(order, ())]

    def reopen(self, event: Event) -> None:
        if event.closed is not None:
            event.closed = None
            event.revision += 1

    def close(self, event: Event, mark: Decimal | None = None, at: int = 0) -> None:
        """Settle an event completely or not at all."""
        fills = [f for f in self.fills.values() if f.symbol == event.symbol]
        ours = self.event_fills(event)
        before = event.closed, event.at, event.mark
        if event.mark is None and mark is not None and not ours:
            event.mark, event.at = mark, at
        if ours:
            event.mark, event.at = None, max(f.at for f in ours)
        event.closed = max((f.seq for f in fills if f.seq < self._next(event)), default=0)
        try:
            self.books()
        except rules.Hold:
            event.closed, event.at, event.mark = before
            raise

    def _next(self, event: Event) -> float:
        """Where the following event of the same symbol begins."""
        known = list(self.events)
        later = [self.events[i] for i in known[known.index(event.id) + 1 :]]
        fills = [f.seq for e in later if e.symbol == event.symbol for f in self.event_fills(e)]
        return min(fills, default=float("inf"))

    def stops(self) -> list[int]:
        """When each independent stop event happened. How it was finished does not matter."""
        out = []
        for event in self.events.values():
            hit = [f.at for f in self.event_fills(event) if event.orders[f.order] == STOP]
            if hit:
                out.append(min(hit))
        return sorted(out)

    def last_event(self, symbol: str) -> int | None:
        """The last moment an account event traded or settled this symbol."""
        times = []
        for event in self.events.values():
            if event.symbol == symbol:
                times += [f.at for f in self.event_fills(event)]
                times += [event.at] if event.mark is not None else []
        return max(times, default=None)

    # calculation

    def books(self, until: int | None = None) -> Books:
        """The books now, or as they stood at `until` with the settlement of that moment."""
        out = Books({**{s: Book(self.capital / 2) for s in STRATEGIES}, LOOSE: Book(ZERO)})
        named = {f.symbol for f in self.fills.values()}
        for symbol in sorted(named | {f.symbol for f in self.fundings.values()}):
            self._replay(out, symbol, until)
        return out

    def _replay(self, out: Books, symbol: str, until: int | None) -> None:
        def seen(at: int, inclusive: bool = False) -> bool:
            return until is None or at < until or (inclusive and at == until)

        fills = [f for f in self.fills.values() if f.symbol == symbol and seen(f.at)]
        fills.sort(key=lambda f: (f.seq, f.id))
        funds = [f for f in self.fundings.values() if f.symbol == symbol and seen(f.at, True)]
        funds.sort(key=lambda f: (f.at, f.id))
        events = [e for e in self.events.values() if e.symbol == symbol]
        ends = [e for e in events if e.closed is not None and seen(e.at)]
        ends.sort(key=lambda e: (e.closed, e.id))
        opened = [f.seq for e in events if e.closed is None for f in self.event_fills(e)]
        loose = min(opened, default=None)  # from here on nothing can be shared out yet
        share = _Share(self.steps.get(symbol, ZERO))
        while fills or funds or ends:
            if (
                funds
                and (not fills or funds[0].at <= fills[0].at)
                and (not ends or funds[0].at <= ends[0].at)
            ):
                self._pay(out, funds.pop(0))
            elif ends and (not fills or (ends[0].closed or 0) < fills[0].seq):
                if loose is None or (ends[0].closed or 0) < loose:
                    self._settle(out, ends[0])
                ends.pop(0)
                share.reset()
            else:
                fill = fills.pop(0)
                owner = self.owners[fill.order]
                if owner in STRATEGIES:
                    self._order(fill, fills)
                    out.side[owner].trade(symbol, fill.quantity, fill.price, fill.fee)
                    share.reset()
                elif loose is not None and fill.seq >= loose:
                    out.side[LOOSE].trade(symbol, fill.quantity, fill.price, fill.fee)
                else:
                    self._order(fill, fills)
                    held = {s: out.held(s, symbol) for s in STRATEGIES}
                    for name, part in share.parts(owner, held, fill.quantity).items():
                        fee = fill.fee * abs(part) / abs(fill.quantity)
                        out.side[name].trade(symbol, part, fill.price, fee)
                move(out.net, out.average, symbol, out.position(symbol), fill.quantity, fill.price)

    def _order(self, fill: Fill, later: list[Fill]) -> None:
        """A strategy's fill and an event's fill with one number have no known order."""
        ours = self.owners[fill.order] in STRATEGIES
        for other in later:
            if other.seq != fill.seq:
                return
            event = other if ours else fill
            if (self.owners[other.order] in STRATEGIES) != ours:
                if self.events[self.owners[event.order]].closed is not None:
                    raise rules.Hold(f"the order of the fills at {fill.seq} is unknown")

    def _settle(self, out: Books, event: Event) -> None:
        """Close what the strategies still hold against each other, once the position is zero."""
        r, d = (out.held(s, event.symbol) for s in STRATEGIES)
        if not r or r + d:
            return
        fills = self.event_fills(event)
        if fills:
            size = sum((abs(f.quantity) for f in fills), ZERO)
            price = sum((abs(f.quantity) * f.price for f in fills), ZERO) / size
        elif event.kind == CLEAN and event.mark is not None:
            price = event.mark
        elif event.kind == CLEAN:
            raise rules.Hold(f"{event.symbol} has no price to settle at")
        else:
            return
        for name, held in zip(STRATEGIES, (r, d), strict=True):
            out.side[name].trade(event.symbol, -held, price)

    def _pay(self, out: Books, funding: Funding) -> None:
        """Longs pay a positive rate. Only a rounding difference may be given to a strategy."""
        symbol = funding.symbol
        owed = {
            s: -b.quantity.get(symbol, ZERO) * funding.mark * funding.rate
            for s, b in out.side.items()
        }
        paid = funding.amount
        if paid is None and not out.position(symbol):
            paid = ZERO
        rest = None if paid is None else paid - sum(owed.values(), ZERO)
        if rest is None or abs(rest) > self.rounding:
            out.problems.append(f"the funding {funding.id} does not match the position")
            owed, rest = {LOOSE: paid or ZERO}, ZERO
        elif rest:
            r, d = (abs(out.held(s, symbol)) for s in STRATEGIES)
            owed["D" if d > r else "R"] += rest
        for name, amount in owed.items():
            out.side[name].cash += amount
            out.side[name].funding += amount


class _Share:
    """Divides the fills of an event by the quantities just before them."""

    def __init__(self, step: Decimal) -> None:
        self.step = step
        self.reset()

    def reset(self, event: str = "", held: Mapping[str, Decimal] | None = None) -> None:
        self.event, self.held = event, dict(held or {})
        self.done = self.given = ZERO

    def parts(self, event: str, held: Mapping[str, Decimal], change: Decimal) -> dict[str, Decimal]:
        net = held["R"] + held["D"]
        if not pieces.shrinks(net, change):
            raise rules.Hold("an account fill does not shrink the position")
        if event != self.event:
            self.reset(event, held)
        r, d = self.held["R"], self.held["D"]
        if r * d <= 0:  # only the strategy on the side of the position
            return {"R" if r * net > 0 else "D": change}
        if self.step <= 0:
            raise rules.Hold("the quantity step is unknown")
        self.done += abs(change)
        units = self.done * abs(r) / abs(r + d) / self.step
        total = units.to_integral_value(ROUND_DOWN) * self.step
        part = (total - self.given).copy_sign(change)
        self.given = total
        out = {"R": part, "D": change - part}
        return {s: q for s, q in out.items() if q}
