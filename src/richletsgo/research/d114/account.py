"""Gate 2: one isolated 10,000 USDT account per market (common rules sections 4.7 and 5)."""

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, localcontext
from typing import Any

from .contracts import ContractId
from .evidence import Evidence
from .gate1 import Settled, settlements
from .model import (
    CONTEXT,
    FEE,
    ZERO,
    Bar,
    Exit,
    Feed,
    Order,
    Session,
    down,
    exit_at_open,
    exit_in_bar,
    held_at_setup,
)
from .rules import DAY, FIVE, InputError, Market
from .specs import MAX_LEVERAGE, Spec

CAPITAL = Decimal(10_000)
ENTRIES, STREAK, POSITIONS = 5, 3, 3
TRADE_RISK, DAY_LOSS = Decimal("0.003"), Decimal("0.015")
SINGLE, TOTAL, MARGIN = Decimal("0.5"), Decimal("1.5"), Decimal("0.1")
BUFFER, KEEP = Decimal("0.5"), Decimal("0.8")
GOAL = Decimal("1.01")


class Unresolved(InputError):
    """A position could not be closed at an observed price; gate 2 stays undecided."""


@dataclass
class Position:
    order: Order
    quantity: Decimal
    margin: Decimal
    leverage: int
    tier: Decimal  # chosen maintenance margin rate m
    liquidation: Decimal  # Q
    substituted: frozenset[str]
    after_goal: bool
    last: Decimal  # price already processed for this contract
    due: list[Settled]
    settled: list[Settled] = field(default_factory=list)

    @property
    def side(self) -> int:
        return self.order.signal.side

    def value(self) -> Decimal:
        return self.side * self.quantity * (self.last - self.order.price)

    def pending_funding(self, at: int) -> Decimal:
        return self.quantity * self.order.funding_unit * sum(t > at for t in self.order.due)

    def closing_cost(self) -> Decimal:
        return self.quantity * self.order.stop * self.order.rate

    def added_risk(self, at: int) -> Decimal:
        gap = max(ZERO, self.side * (self.last - self.order.stop))
        return self.quantity * gap + self.closing_cost() + self.pending_funding(at)


@dataclass(frozen=True)
class Closed:
    position: Position
    exit: Exit
    fee: Decimal
    slippage: Decimal
    funding: Decimal
    net: Decimal
    sequence: int


@dataclass(frozen=True)
class Refused:
    order: Order
    reason: str


@dataclass
class DayRow:
    day: int
    open_day: bool
    start: Decimal
    end: Decimal
    entries: int = 0
    turnover: Decimal = ZERO  # absolute filled notional, both ways
    goal_at: int | None = None
    goal_equity: Decimal | None = None
    slots_left: int | None = None
    stopped: str | None = None
    streak: int = 0


@dataclass
class Result:
    days: list[DayRow]
    closed: list[Closed]
    refused: list[Refused]
    held: int
    overlaps: list[dict[str, Any]]  # stop and Q reached inside one bar
    liquidations: list[dict[str, Any]]
    end: Decimal
    peak_at: int | None
    trough_at: int | None
    drawdown: Decimal
    within_limit: bool  # every equity stayed at or above 80% of its peak
    stop_at: int | None  # L6
    ended: dict[str, Any] | None  # liquidation or ruin
    exposure: dict[str, Any]
    most_positions: int
    longest_streak: int


class Account:
    def __init__(self, first: int) -> None:
        self.cash = CAPITAL
        self.peak = CAPITAL
        self.peak_seen: int = first
        self.positions: dict[ContractId, Position] = {}
        self.closed: list[Closed] = []
        self.refused: list[Refused] = []
        self.latest: dict[ContractId, tuple[int, int | None]] = {}
        self.day = DayRow(first, False, CAPITAL, CAPITAL)
        self.drawdown = ZERO
        self.peak_at: int | None = None
        self.trough_at: int | None = None
        self.within = True
        self.stop_at: int | None = None
        self.ended: dict[str, Any] | None = None
        self.overlaps: list[dict[str, Any]] = []
        self.liquidations: list[dict[str, Any]] = []
        self.held = 0
        self.most = 0

    def equity(self) -> Decimal:
        return self.cash + sum((p.value() for p in self.positions.values()), ZERO)

    def update(self, at: int) -> Decimal:
        """After every event: peak, drawdown, permanent stop, day stop and the +1% mark."""
        value = self.equity()
        if value > self.peak:
            self.peak, self.peak_seen = value, at
        fall = (self.peak - value) / self.peak
        if fall > self.drawdown:
            self.drawdown, self.peak_at, self.trough_at = fall, self.peak_seen, at
        if value < self.peak * KEEP:
            self.within = False
        if value <= self.peak * KEEP and self.stop_at is None:
            self.stop_at = at
        day = self.day
        if day.start > 0:
            if day.start - value >= DAY_LOSS * day.start:
                self.halt_day("loss")
            if day.goal_at is None and value >= GOAL * day.start:
                day.goal_at, day.goal_equity = at, value
                day.slots_left = ENTRIES - day.entries
        if value <= 0 and self.ended is None:
            self.ended = {"kind": "ruin", "at": at}
        return value

    def halt_day(self, reason: str) -> None:
        self.day.stopped = self.day.stopped or reason

    def new_day(self, day: int, open_day: bool) -> None:
        if self.positions:
            raise Unresolved("a position crossed the UTC day")
        self.day = DayRow(day, open_day, self.cash, self.cash)

    def settle(self, at: int) -> None:
        for _, position in sorted(self.positions.items()):
            while position.due and position.due[0].at == at:
                payment = position.due.pop(0)
                position.settled.append(payment)
                self.cash -= position.quantity * payment.paid(position.side)
                self.update(at)

    def close(self, position: Position, found: Exit) -> None:
        order = position.order
        contract = order.signal.contract
        turned = position.quantity * found.price
        self.cash += position.side * position.quantity * (found.price - order.price)
        self.cash -= turned * order.rate
        del self.positions[contract]
        self.latest[contract] = order.signal.at, found.at
        both = turned + position.quantity * order.price
        funding = position.quantity * sum((s.paid(position.side) for s in position.settled), ZERO)
        gross = position.side * position.quantity * (found.price - order.price)
        net = gross - both * order.rate - funding
        fee, slip = both * FEE, both * order.slippage
        self.closed.append(Closed(position, found, fee, slip, funding, net, len(self.closed)))
        self.day.turnover += turned
        self.day.streak = self.day.streak + 1 if net < 0 else 0
        if self.day.streak >= STREAK:
            self.halt_day("streak")
        self.update(found.at)

    def close_all(self, at: int, opens: Mapping[ContractId, Bar | None], reason: str) -> None:
        """After a liquidation or ruin: only at prices observed at this instant."""
        for contract, position in sorted(self.positions.items()):
            bar = opens.get(contract)
            if bar is None:
                raise Unresolved(f"{contract.text()} cannot be closed after {reason}")
            self.close(position, Exit(at, position.last, reason))


def choose(
    order: Order, rules: Mapping[str, Decimal], spec: Spec, account: Account, value: Decimal
) -> tuple[Decimal, Decimal, int, Decimal, Decimal] | str:
    """(quantity, margin, leverage, m, Q), or the reason the order is refused."""
    at, price, side = order.signal.at, order.price, order.signal.side
    held = [p for _, p in sorted(account.positions.items())]
    start = account.day.start
    base = min(start, value)
    if len(held) >= POSITIONS:
        return "positions"
    risk = sum((p.added_risk(at) for p in held), ZERO)
    budget = min(TRADE_RISK * base, DAY_LOSS * start - max(ZERO, start - value) - risk)
    if budget <= 0:
        return "risk_budget"
    quantity = down(budget / (order.distance + order.cost), rules["qtyStep"])
    notional = quantity * price
    if quantity < rules["minOrderQty"] or notional < rules["minNotionalValue"] or quantity <= 0:
        return "below_minimum"
    if quantity > rules["maxMktOrderQty"]:
        return "above_maximum"
    if notional > SINGLE * base:
        return "contract_limit"
    if sum((p.quantity * p.last for p in held), ZERO) + notional > TOTAL * base:
        return "total_limit"
    tier = next((t for t in spec.tiers if notional <= t.cap), None)
    if tier is None:
        return "risk_tier"
    free = value - sum((p.margin + p.closing_cost() + p.pending_funding(at) for p in held), ZERO)
    reason = "leverage_grid"
    order_of = ("leverage_grid", "margin_budget", "balance", "liquidation_distance")
    for leverage in range(1, MAX_LEVERAGE + 1):
        step = Decimal(leverage)
        if not rules["minLeverage"] <= step <= min(rules["maxLeverage"], tier.leverage):
            continue
        if (step - rules["minLeverage"]) % rules["leverageStep"]:
            continue
        margin = notional / step
        liquidation = price * (1 - side * (1 / step - tier.margin))
        if margin > MARGIN * base:
            failed = "margin_budget"
        elif margin + quantity * order.cost > free:
            failed = "balance"
        elif 1 / step <= tier.margin or order.distance > BUFFER * abs(price - liquidation):
            failed = "liquidation_distance"
        else:
            return quantity, margin, leverage, tier.margin, liquidation
        reason = max(reason, failed, key=order_of.index)
    return reason


def enter(account: Account, order: Order, spec: Spec, feed: Feed) -> None:
    signal = order.signal
    latest = account.latest.get(signal.contract)
    if latest is not None and held_at_setup(signal, *latest):
        account.held += 1
        return
    day = account.day
    if account.stop_at is not None:
        reason: str | None = "permanent_stop"
    elif day.entries >= ENTRIES:
        reason = "daily_entries"
    else:
        reason = f"day_{day.stopped}" if day.stopped else None
    if reason is not None:
        account.refused.append(Refused(order, reason))
        return
    found = choose(order, spec.at(signal.reference), spec, account, account.equity())
    if isinstance(found, str):
        account.refused.append(Refused(order, found))
        return
    quantity, margin, leverage, tier, liquidation = found
    until = signal.session.flat
    account.positions[signal.contract] = Position(
        order,
        quantity,
        margin,
        leverage,
        tier,
        liquidation,
        spec.substitutes,
        day.goal_at is not None,
        order.price,
        list(settlements(feed, signal.contract, signal.segment, signal.at, until)),
    )
    account.latest[signal.contract] = signal.at, None
    account.cash -= quantity * order.price * order.rate
    day.entries += 1
    day.turnover += quantity * order.price
    account.most = max(account.most, len(account.positions))
    account.update(signal.at)


def boundary(account: Account, at: int, opens: Mapping[ContractId, Bar | None]) -> None:
    """Funding, then new opens, then liquidation, then gap and time exits, in contract order."""
    account.settle(at)
    if account.ended:
        _revalue(account, opens, 0)
        account.close_all(at, opens, "ruin")
        return
    _revalue(account, opens, 0)
    account.update(at)
    hit = [
        (contract, position)
        for contract, position in sorted(account.positions.items())
        if (bar := opens.get(contract)) is not None
        and position.side * (bar[0] - position.liquidation) <= 0
    ]
    if hit:
        account.ended = {"kind": "liquidation", "at": at}
        for contract, position in hit:
            account.close(position, Exit(at, position.last, "liquidation"))
            bar = opens[contract]
            assert bar is not None
            account.liquidations.append(_contact(position, account.closed[-1], bar))
        account.close_all(at, opens, "account_ended")
        return
    for contract, position in sorted(account.positions.items()):
        if account.ended:
            break
        bar = opens.get(contract)
        if bar is None:
            if at == position.order.signal.session.flat:
                raise Unresolved(f"{contract.text()} has no price at its forced exit {at}")
            continue
        found = exit_at_open(position.order, at, bar[0])
        if found is not None:
            account.close(position, found)
    if account.ended:
        account.close_all(at, opens, "ruin")


def inside(account: Account, at: int, bars: Mapping[ContractId, Bar | None]) -> None:
    """Stops and targets of one bar, then its closes."""
    for contract, position in sorted(account.positions.items()):
        bar = bars.get(contract)
        if bar is None or account.ended:
            continue
        found = exit_in_bar(position.order, at, bar)
        if found is None:
            continue
        account.close(position, found)
        extreme = bar[2] if position.side > 0 else bar[1]
        if found.reason == "stop" and position.side * (extreme - position.liquidation) <= 0:
            account.overlaps.append(_contact(position, account.closed[-1], bar))
    end = at + FIVE - 1
    if not account.ended:
        _revalue(account, bars, 3)
        account.update(end)
    if account.ended:
        account.close_all(end, bars, "ruin")


def _revalue(account: Account, bars: Mapping[ContractId, Bar | None], column: int) -> None:
    for contract, position in account.positions.items():
        bar = bars.get(contract)
        if bar is not None:
            position.last = bar[column]


def _contact(position: Position, closed: Closed, bar: Bar) -> dict[str, Any]:
    signal = position.order.signal
    return {
        "contract": signal.contract.text(),
        "entry": signal.at,
        "side": signal.side,
        "at": closed.exit.at,
        "open": bar[0],
        "high": bar[1],
        "low": bar[2],
        "stop": position.order.stop,
        "liquidation": position.liquidation,
        "fill": closed.exit.price,
        "net": closed.net,
    }


def simulate(
    market: Market,
    calendar: Callable[[int], Sequence[Session]],
    orders: Sequence[Order],
    specs: Mapping[ContractId, Spec],
    feed: Feed,
    evidence: Evidence,
) -> Result:
    """Every evaluated calendar day gets a row, also after the account stopped or ended."""
    queue: dict[int, list[Order]] = {}
    for order in orders:
        queue.setdefault(order.signal.session.day, []).append(order)
    account = Account(market.segments[0].trade[0])
    rows: list[DayRow] = []
    total, peak, closes = ZERO, ZERO, 0
    with localcontext(CONTEXT):
        for index, segment in enumerate(market.segments):
            by_day = {s.day: s for s in calendar(index)}
            for day in range(*segment.trade, DAY):
                session = by_day.get(day)
                account.new_day(day, session is not None)
                if session is not None:
                    closes += (session.end - session.start) // FIVE
                    if account.ended is None:
                        for used in _run_day(
                            account, session, queue.get(day, []), specs, feed, evidence
                        ):
                            total += used
                            peak = max(peak, used)
                account.day.end = account.cash
                rows.append(account.day)
        return Result(
            rows,
            account.closed,
            account.refused,
            account.held,
            account.overlaps,
            account.liquidations,
            account.cash,
            account.peak_at,
            account.trough_at,
            account.drawdown,
            account.within,
            account.stop_at,
            account.ended,
            {"five_minute_closes": closes, "mean": total / closes if closes else None, "max": peak},
            account.most,
            _longest_run(account.closed),
        )


def _longest_run(closed: Sequence[Closed]) -> int:
    """Losing trades in a row over the whole ledger; only the daily stop starts over at midnight."""
    longest = run = 0
    for trade in closed:
        run = run + 1 if trade.net < 0 else 0
        longest = max(longest, run)
    return longest


def _run_day(
    account: Account,
    session: Session,
    orders: Sequence[Order],
    specs: Mapping[ContractId, Spec],
    feed: Feed,
    evidence: Evidence,
) -> list[Decimal]:
    """Exposure (absolute notional over equity) at each five-minute close with a position."""
    exposure: list[Decimal] = []
    due: dict[int, list[Order]] = {}
    for order in orders:
        due.setdefault(order.signal.at, []).append(order)
    if not due:
        return exposure
    first = min(due)
    bars = {
        c: evidence.tradable(c, feed.bars(c, first, session.end))
        for c in sorted({o.signal.contract for o in orders})
    }
    for at in range(first, session.flat + FIVE, FIVE):
        now = {c: found.get(at) for c, found in bars.items()}
        if account.positions:
            boundary(account, at, now)
        for order in sorted(due.get(at, []), key=lambda o: (o.signal.rank, o.signal.contract)):
            if account.ended is None:
                enter(account, order, specs[order.signal.contract], feed)
        if account.positions:
            inside(account, at, now)
            value = account.equity()
            if value > 0:
                held = sum((p.quantity * p.last for p in account.positions.values()), ZERO)
                exposure.append(held / value)
        if account.ended is not None:
            break
    return exposure


def judge(market: Market, result: Result) -> dict[str, Any]:
    """Compared without rounding: end/start >= 1.15^years and every equity >= 80% of its peak."""
    if market.name == "coin":
        top, bottom = 57, 12
    else:
        top, bottom = sum((b - a) // DAY for a, b in (s.trade for s in market.segments)), 365
    with localcontext(CONTEXT):
        ratio = result.end / CAPITAL
        growth = ratio > 0 and ratio**bottom >= Decimal("1.15") ** top
        annual = ratio ** (Decimal(bottom) / top) - 1 if ratio > 0 else None
        ruined = result.ended is not None and result.ended["kind"] == "ruin"
        conditions = {
            "annual_return_at_least_15pct": growth,
            "drawdown_at_most_20pct": result.within_limit,
            "no_liquidation_or_ruin": result.ended is None,
        }
        return {
            "verdict": "PASS" if all(conditions.values()) else "FAIL",
            "conditions": conditions,
            "start": CAPITAL,
            "end": result.end,
            "total_return": ratio - 1,
            "annual_return": None if ruined or result.end <= 0 else annual,
            "years": [top, bottom],
            "max_drawdown": result.drawdown,
        }


def refusal_counts(result: Result) -> dict[str, int]:
    return dict(sorted(Counter(r.reason for r in result.refused).items()))
