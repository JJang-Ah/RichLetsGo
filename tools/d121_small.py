"""D121 weights as orders a small account can really send. No network, keys or live orders.

The rules are in docs/tasks/M2-22b-small-account.md. Each strategy keeps its own quantities and
money; the exchange only knows one net position per symbol. Hours count as in d121_rules.
"""

import csv
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from decimal import ROUND_DOWN, Decimal
from pathlib import Path
from typing import Any

import d121_rules as rules

ZERO = Decimal(0)
STRATEGIES = ("R", "D")  # relative strength, D120 confidence
MAX_EXPOSURE = 3
DEFAULT_NOTIONAL = Decimal(5)  # where the exchange leaves the field empty


def exact(number: float) -> Decimal:
    value = Decimal(str(number))
    if not value.is_finite():
        raise rules.Hold("a number is missing or infinite")
    return value


# --- contract limits ------------------------------------------------------------------------


@dataclass(frozen=True)
class Spec:
    step: Decimal
    minimum: Decimal
    notional: Decimal
    largest: Decimal  # one market order

    def __post_init__(self) -> None:
        if not (self.step > 0 and self.minimum > 0 and self.notional >= 0 and self.largest >= 0):
            raise rules.Hold("a contract limit is invalid")

    def down(self, quantity: Decimal) -> Decimal:
        """Toward zero to the step; below the smallest order there is nothing to hold."""
        units = (quantity / self.step).to_integral_value(ROUND_DOWN) * self.step
        return units if abs(units) >= self.minimum else ZERO


def load_specs(path: Path) -> dict[str, Spec]:
    with path.open(encoding="utf-8", newline="") as stream:
        return {
            row["symbol"]: Spec(
                Decimal(row["qty_step"]),
                Decimal(row["min_qty"]),
                Decimal(row["min_notional"] or DEFAULT_NOTIONAL),
                Decimal(row["max_market_qty"] or 0),
            )
            for row in csv.DictReader(stream)
        }


# --- orders ---------------------------------------------------------------------------------


@dataclass
class Order:
    id: str
    strategy: str
    symbol: str
    quantity: Decimal  # signed
    price: Decimal
    kind: str  # enter, add, reduce, exit or flip, seen from the strategy
    reduce_only: bool = False
    filled: Decimal = ZERO
    executions: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Skip:
    hour: int
    strategy: str
    symbol: str
    kind: str
    reason: str  # "quantity" or "notional"
    amount: Decimal


class Exchange:
    """A one-way account: one net position per symbol, and no idea which strategy sent an order."""

    def __init__(self, specs: Mapping[str, Spec]) -> None:
        self.specs = specs
        self.position: dict[str, Decimal] = {}

    def send(self, order: Order) -> Decimal:
        """Fill a market order completely, or refuse it the way the exchange would."""
        spec, net = self.specs[order.symbol], self.position.get(order.symbol, ZERO)
        size = abs(order.quantity)
        if size < spec.minimum or size % spec.step or size > spec.largest:
            raise rules.Hold(f"{order.id}: the exchange refuses this quantity")
        if order.reduce_only:
            if net * order.quantity >= 0:
                raise rules.Hold(f"{order.id}: nothing to reduce")
            size = min(size, abs(net))  # trimmed, never reversed
        elif size * order.price < spec.notional:
            raise rules.Hold(f"{order.id}: below the minimum order value")
        done = size.copy_sign(order.quantity)
        self.move(order.symbol, net + done)
        return done

    def move(self, symbol: str, quantity: Decimal) -> None:
        if quantity:
            self.position[symbol] = quantity
        else:
            self.position.pop(symbol, None)


# --- the two books --------------------------------------------------------------------------


@dataclass
class Book:
    equity: Decimal
    quantity: dict[str, Decimal] = field(default_factory=dict)
    fees: Decimal = ZERO
    funding: Decimal = ZERO
    traded: Decimal = ZERO


def kind_of(old: Decimal, new: Decimal) -> str:
    if not old:
        return "enter"
    if not new:
        return "exit"
    if old * new < 0:
        return "flip"
    return "add" if abs(new) > abs(old) else "reduce"


@dataclass
class SmallAccount:
    """Two books beside one exchange position. After a Hold, go back to the last saved state."""

    hour: int
    capital: Decimal
    books: dict[str, Book]
    orders: dict[str, Order] = field(default_factory=dict)  # of this hour only
    drawdown: rules.Drawdown = field(default_factory=rules.Drawdown)

    @classmethod
    def start(cls, capital: Decimal, hour: int) -> "SmallAccount":
        books = {s: Book(capital / 2) for s in STRATEGIES}
        return cls(hour, capital, books, drawdown=rules.Drawdown(float(capital)))

    @property
    def equity(self) -> Decimal:
        return sum((b.equity for b in self.books.values()), ZERO)

    def net(self) -> dict[str, Decimal]:
        total: dict[str, Decimal] = {}
        for book in self.books.values():
            for symbol, quantity in book.quantity.items():
                total[symbol] = total.get(symbol, ZERO) + quantity
        return {s: q for s, q in total.items() if q}

    def reconcile(self, position: Mapping[str, Decimal]) -> None:
        """A difference has no known owner, so it is never shared out."""
        ours, theirs = self.net(), {s: q for s, q in position.items() if q}
        if ours != theirs:
            wrong = sorted(s for s in ours.keys() | theirs.keys() if ours.get(s) != theirs.get(s))
            raise rules.Hold(f"the books and the exchange differ on {', '.join(wrong)}")

    # hourly settlement

    def settle(self, market: rules.Market, hour: int) -> list[str]:
        """Price change and funding of every book on its own quantities. Returns ended symbols."""
        if hour != self.hour + 1:
            raise rules.Hold(f"expected hour {self.hour + 1}, got {hour}")
        books, ended = {}, set()
        for name, book in self.books.items():
            change, paid, left = ZERO, ZERO, {}
            for symbol, quantity in book.quantity.items():
                before = rules.valid_bar(market, symbol, self.hour)
                opened, closed = exact(before[0]), exact(before[3])
                if market.bar(symbol, hour) is None:
                    if not market.delisted(symbol, hour):
                        raise rules.Hold(f"{symbol} has no bar at hour {hour} and no record")
                    loss = abs(quantity) * closed * exact(rules.DELISTING_LOSS)
                    change += quantity * (closed - opened) - loss
                    ended.add(symbol)
                else:
                    now = exact(rules.valid_bar(market, symbol, hour)[0])
                    change += quantity * (now - opened)
                    left[symbol] = quantity
                rate = market.funding(symbol, hour)
                if rate is not None:
                    if not abs(rate) < 1:
                        raise rules.Hold(f"{symbol} has an invalid funding rate at hour {hour}")
                    paid -= quantity * closed * exact(rate)
            books[name] = Book(
                book.equity + change + paid, left, book.fees, book.funding + paid, book.traded
            )
        # Assigned together, so a Hold above leaves the account as it was.
        self.books, self.hour, self.orders = books, hour, {}
        self.check()
        self.drawdown.boundary(float(self.equity))
        return sorted(ended)

    # orders

    def wanted(
        self,
        market: rules.Market,
        specs: Mapping[str, Spec],
        targets: Mapping[str, Mapping[str, float] | None],
    ) -> tuple[list[Order], list[Skip]]:
        """What every strategy would change now, reductions first. None keeps the quantities."""
        orders, skips = [], []
        for name in STRATEGIES:
            weights, book = targets[name], self.books[name]
            if weights is None:
                continue
            for symbol in sorted(set(weights) | set(book.quantity)):
                weight, old = weights.get(symbol, 0.0), book.quantity.get(symbol, ZERO)
                if not weight and not old:
                    continue
                if symbol not in specs:
                    raise rules.Hold(f"{symbol} has no contract limits")
                price = exact(rules.valid_bar(market, symbol, self.hour)[0])
                ideal = book.equity * exact(weight) / price
                new = specs[symbol].down(ideal)
                if new != old:
                    label = f"{name}-{self.hour}-{symbol}"
                    orders.append(Order(label, name, symbol, new - old, price, kind_of(old, new)))
                elif not old:
                    amount = abs(ideal) * price
                    skips.append(Skip(self.hour, name, symbol, "enter", "quantity", amount))
        orders.sort(key=lambda o: (o.kind not in ("exit", "reduce"), STRATEGIES.index(o.strategy)))
        return orders, skips

    def judge(self, order: Order, spec: Spec) -> Skip | None:
        """Decide just before sending, because earlier fills moved the net position.

        Only an order that shrinks the strategy's holding and the net position is free of the
        minimum value. When the strategies disagree, closing one of them can grow the net.
        """
        net, size = self.net().get(order.symbol, ZERO), abs(order.quantity)
        shrinks = net * order.quantity < 0 and size <= abs(net)
        order.reduce_only = order.kind in ("exit", "reduce") and shrinks
        amount = size * order.price
        reason = None
        if size < spec.minimum:
            reason = "quantity"
        elif not order.reduce_only and amount < spec.notional:
            reason = "notional"
        if reason:
            return Skip(self.hour, order.strategy, order.symbol, order.kind, reason, amount)
        if order.id in self.orders:
            raise rules.Hold(f"{order.id} was already sent")
        self.orders[order.id] = order
        return None

    def fill(self, order_id: str, execution: str, quantity: Decimal, rate: float) -> None:
        """Book one execution to the strategy named by its order; `rate` is fee plus slippage."""
        order = self.orders.get(order_id)
        if order is None:
            raise rules.Hold(f"an execution belongs to no order of ours: {order_id}")
        if execution in order.executions:
            return
        if quantity * order.quantity <= 0 or abs(order.filled + quantity) > abs(order.quantity):
            raise rules.Hold(f"{order_id} was filled in a way it was not ordered")
        book, amount = self.books[order.strategy], abs(quantity) * order.price
        cost = amount * exact(rate)
        held = book.quantity.get(order.symbol, ZERO) + quantity
        if held:
            book.quantity[order.symbol] = held
        else:
            book.quantity.pop(order.symbol, None)
        book.equity -= cost
        book.fees += cost
        book.traded += amount
        order.filled += quantity
        order.executions.append(execution)
        self.check()

    def trade(
        self,
        market: rules.Market,
        exchange: Exchange,
        targets: Mapping[str, Mapping[str, float] | None],
        slippage_times: float = 1,
    ) -> list[Skip]:
        """Send everything that is allowed, one order at a time."""
        orders, skips = self.wanted(market, exchange.specs, targets)
        for order in orders:
            skip = self.judge(order, exchange.specs[order.symbol])
            if skip:
                skips.append(skip)
                continue
            rate = rules.cost_rate(market.daily_turnover(order.symbol, self.hour), slippage_times)
            self.fill(order.id, "1", exchange.send(order), rate)
        self.reconcile(exchange.position)
        self.drawdown.low(self.worst(market))
        return skips

    # checks

    def check(self) -> None:
        for name, book in self.books.items():
            if not book.equity > 0:
                raise rules.Hold(f"book {name} has no money left")

    def worst(self, market: rules.Market) -> float:
        """Equity if every holding met its worst price of this hour at the same moment."""
        total = self.equity
        for book in self.books.values():
            for symbol, quantity in book.quantity.items():
                o, h, low, _ = rules.valid_bar(market, symbol, self.hour)
                total += quantity * (exact(low if quantity > 0 else h) - exact(o))
        return float(total)

    def exposure(self, market: rules.Market) -> float:
        """Both strategies' notional, not the net, over the equity."""
        total = ZERO
        for book in self.books.values():
            for symbol, quantity in book.quantity.items():
                total += abs(quantity) * exact(rules.valid_bar(market, symbol, self.hour)[0])
        ratio = float(total / self.equity)
        if ratio > MAX_EXPOSURE:
            raise rules.Hold(f"exposure is {ratio:.2f} times the equity")
        return ratio

    # saved state

    def dump(self) -> dict[str, Any]:
        """Plain JSON values; every amount is text so nothing is rounded."""

        def plain(value: Any) -> Any:
            if isinstance(value, Decimal):
                return str(value)
            if isinstance(value, dict):
                return {k: plain(v) for k, v in value.items()}
            return value

        state: dict[str, Any] = plain(asdict(self))
        return state

    @classmethod
    def load(cls, state: Mapping[str, Any]) -> "SmallAccount":
        def book(b: Mapping[str, Any]) -> Book:
            held = {s: Decimal(q) for s, q in b["quantity"].items()}
            return Book(
                Decimal(b["equity"]), held, *(Decimal(b[k]) for k in ("fees", "funding", "traded"))
            )

        def order(o: Mapping[str, Any]) -> Order:
            amounts = {k: Decimal(o[k]) for k in ("quantity", "price", "filled")}
            return Order(**{**o, **amounts, "executions": list(o["executions"])})

        return cls(
            state["hour"],
            Decimal(state["capital"]),
            {s: book(state["books"][s]) for s in STRATEGIES},
            {k: order(o) for k, o in state["orders"].items()},
            rules.Drawdown(**state["drawdown"]),
        )
