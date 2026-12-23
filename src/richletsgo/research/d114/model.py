"""Shared strategy records, session times and fill rules of both gates (common rules section 4)."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Context, Decimal, localcontext
from functools import wraps
from typing import Any, Protocol

from .contracts import ContractId
from .rules import DAY, FIVE, Market, Segment

CONTEXT = Context(prec=50, rounding=ROUND_HALF_EVEN)
ZERO = Decimal(0)
FEE = Decimal("0.00055")
COST_SHARE = Decimal("0.30")


def exact[**P, R](function: Callable[P, R]) -> Callable[P, R]:
    """Run a whole step with the registered 50 digits, lazily computed results included."""

    @wraps(function)
    def wrapped(*args: P.args, **kwargs: P.kwargs) -> R:
        with localcontext(CONTEXT):
            return function(*args, **kwargs)

    return wrapped


type Bar = tuple[Decimal, Decimal, Decimal, Decimal]  # open, high, low, close


@dataclass(frozen=True)
class Session:
    """One trading day. Entries must come before `flat`, where every remainder is closed."""

    start: int
    end: int

    @property
    def day(self) -> int:
        return self.start // DAY * DAY

    @property
    def flat(self) -> int:
        return self.end - FIVE


def sessions(market: Market, segment: Segment, regular: Sequence[Sequence[Any]]) -> list[Session]:
    """UTC days for coins, registered XNYS regular sessions for stocks, inside one window."""
    first, last = segment.data
    if market.name == "coin":
        return [Session(day, day + DAY) for day in range(first, last, DAY)]
    found = [Session(a, b) for a, b, label in regular if label == "regular" and first <= a < last]
    if any(s.end > last or s.end > s.day + DAY for s in found):
        raise ValueError("a regular session leaves its window or its UTC day")
    return sorted(found, key=lambda s: s.start)


class Feed(Protocol):
    """Everything the strategy may read. Each call stays inside one allowed window."""

    def bars(self, contract: ContractId, start: int, end: int) -> dict[int, Bar]:
        """Raw bars as served; `Evidence.tradable` removes those a halt touches."""
        ...

    def hourly(self, contract: ContractId, start: int, end: int) -> dict[int, str]: ...

    def funding(self, contract: ContractId, segment: int) -> list[tuple[int, Decimal]]: ...

    def mark(self, contract: ContractId, at: int) -> tuple[Decimal, bool]:
        """(settlement price, True when the closed-stock substitute was used)."""
        ...


@dataclass(frozen=True)
class Signal:
    contract: ContractId
    segment: int
    week: int
    rank: int
    side: int  # +1 long, -1 short
    setup: int  # end of the pullback bar
    at: int  # end of the breakout bar, also the entry open
    session: Session
    high: Decimal
    low: Decimal
    reference: Decimal  # breakout close, the only price substitutes may use


@dataclass(frozen=True)
class Order:
    """A priced signal that passed every check made before any account exists."""

    signal: Signal
    price: Decimal
    stop: Decimal
    target: Decimal
    distance: Decimal
    hour: int  # H of the D99 grade
    turnover: Decimal  # 30-day daily average at H
    slippage: Decimal
    funding_unit: Decimal  # budget of one settlement per unit
    due: tuple[int, ...]  # settlements expected in (entry, flat]
    substituted: frozenset[str] = frozenset()

    @property
    def rate(self) -> Decimal:
        return FEE + self.slippage

    @property
    def cost(self) -> Decimal:
        return 2 * self.price * self.rate + self.funding_unit * len(self.due)


@dataclass(frozen=True)
class Exit:
    at: int
    price: Decimal
    reason: str


def exit_at_open(order: Order, at: int, price: Decimal) -> Exit | None:
    """Boundary rules for a position carried into this bar."""
    side = order.signal.side
    if side * (price - order.stop) <= 0:
        return Exit(at, price, "stop" if price == order.stop else "stop_gap")
    if side * (price - order.target) >= 0:
        return Exit(at, order.target, "target")
    if at == order.signal.session.flat:
        return Exit(at, price, "time")
    return None


def exit_in_bar(order: Order, at: int, bar: Bar) -> Exit | None:
    """The stop wins when one bar holds both prices; the exit is stamped before the bar ends."""
    _, high, low, _ = bar
    against, favour = (low, high) if order.signal.side > 0 else (high, low)
    if order.signal.side * (against - order.stop) <= 0:
        return Exit(at + FIVE - 1, order.stop, "stop")
    if order.signal.side * (favour - order.target) >= 0:
        return Exit(at + FIVE - 1, order.target, "target")
    return None


def held_at_setup(signal: Signal, entry: int, exit_: int | None) -> bool:
    """M2-15 B4: closing or opening exactly at the setup time still counts as holding."""
    return entry <= signal.setup and (exit_ is None or signal.setup <= exit_)


def down(value: Decimal, step: Decimal) -> Decimal:
    """Largest grid point at or below a positive value."""
    return value // step * step


def up(value: Decimal, step: Decimal) -> Decimal:
    whole, rest = divmod(value, step)
    return (whole + (1 if rest else 0)) * step
