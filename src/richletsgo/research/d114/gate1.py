"""Gate 1: one unit per signal, no capital, no limits between contracts (common rules section 5)."""

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal, localcontext
from typing import Any

from .contracts import ContractId
from .evidence import Evidence
from .model import (
    CONTEXT,
    FEE,
    ZERO,
    Bar,
    Exit,
    Feed,
    Order,
    exit_at_open,
    exit_in_bar,
    held_at_setup,
)
from .rules import DAY, FIVE, InputError

MIN_TRADES = 300
DAILY_ENTRIES = 5

UNDECIDED, FAIL, PASS = "UNDECIDED", "FAIL", "PASS"


@dataclass(frozen=True)
class Settled:
    at: int
    rate: Decimal
    mark: Decimal
    substituted: bool

    def paid(self, side: int) -> Decimal:
        """Paid per unit; negative when received."""
        return side * self.mark * self.rate


@dataclass(frozen=True)
class Trade:
    order: Order
    exit: Exit
    settled: tuple[Settled, ...]

    @property
    def funding(self) -> Decimal:
        return sum((s.paid(self.order.signal.side) for s in self.settled), ZERO)

    @property
    def gross_r(self) -> Decimal:
        order = self.order
        return order.signal.side * (self.exit.price - order.price) / order.distance

    @property
    def cost_r(self) -> Decimal:
        order = self.order
        turned = (order.price + self.exit.price) * order.rate
        return (turned + self.funding) / order.distance

    @property
    def net_r(self) -> Decimal:
        return self.gross_r - self.cost_r


@dataclass(frozen=True)
class Followed:
    trades: list[Trade]
    held: int  # accepted signals whose setup formed while the contract was held
    unresolved: list[Order]  # no price at the forced exit: the market stays undecided


def settlements(
    feed: Feed, contract: ContractId, segment: int, after: int, until: int
) -> tuple[Settled, ...]:
    """Confirmed settlements in (after, until] at the price of their own instant."""
    found = []
    for at, rate in feed.funding(contract, segment):
        if after < at <= until:
            if at % FIVE:
                raise InputError(f"{contract.text()} settles off the five-minute grid")
            mark, substituted = feed.mark(contract, at)
            found.append(Settled(at, rate, mark, substituted))
    return tuple(found)


def leave(order: Order, bars: dict[int, Bar]) -> Exit | None:
    """First exit of one position; bars that a halt removed are waited out."""
    entry, flat = order.signal.at, order.signal.session.flat
    for at in range(entry, flat + FIVE, FIVE):
        bar = bars.get(at)
        if bar is None:
            continue
        found = exit_at_open(order, at, bar[0]) if at > entry else None
        found = found or exit_in_bar(order, at, bar)
        if found is not None:
            return found
    return None


def follow(orders: Sequence[Order], feed: Feed, evidence: Evidence) -> Followed:
    """Orders of one contract in time order."""
    result = Followed([], 0, [])
    held = 0
    last: tuple[int, int | None] | None = None
    with localcontext(CONTEXT):
        for order in orders:
            signal = order.signal
            if last is not None and held_at_setup(signal, *last):
                held += 1
                continue
            session = signal.session
            bars = evidence.tradable(
                signal.contract, feed.bars(signal.contract, signal.at, session.end)
            )
            found = leave(order, bars)
            if found is None:
                result.unresolved.append(order)
                last = signal.at, session.end
                continue
            last = signal.at, found.at
            paid = settlements(feed, signal.contract, signal.segment, signal.at, found.at)
            result.trades.append(Trade(order, found, paid))
    return Followed(result.trades, held, result.unresolved)


def mean(values: Iterable[Decimal]) -> Decimal | None:
    rows = list(values)
    return sum(rows, ZERO) / len(rows) if rows else None


def trade_order(trade: Trade) -> tuple[Any, ...]:
    signal = trade.order.signal
    return signal.at, signal.rank, signal.contract


def entry_day(trade: Trade) -> int:
    return trade.order.signal.at // DAY * DAY


def judge(trades: Sequence[Trade], unresolved: int = 0) -> dict[str, Any]:
    """The three averages decide only with 300 finished trades and no open remainder."""
    with localcontext(CONTEXT):
        trades = sorted(trades, key=trade_order)
        net = {id(t): t.net_r for t in trades}
        # Best first; among equals the earlier signal and the smaller symbol leave first.
        ranked = sorted(
            trades, key=lambda t: (-net[id(t)], t.order.signal.at, t.order.signal.contract)
        )
        removed = -(-len(trades) // 100)
        days: dict[int, list[Decimal]] = {}
        for trade in trades:
            days.setdefault(entry_day(trade), []).append(net[id(trade)])
        averages = {
            "mean_net_r": mean(net.values()),
            "mean_net_r_without_top": mean(net[id(t)] for t in ranked[removed:]),
            "mean_net_r_by_entry_day": mean(m for v in days.values() if (m := mean(v)) is not None),
        }
        conditions: dict[str, bool | None] = {
            name: None if value is None else value > 0 for name, value in averages.items()
        }
        conditions["enough_trades"] = len(trades) >= MIN_TRADES
        if unresolved:
            verdict, reason = UNDECIDED, "a position had no price at its forced exit"
        elif len(trades) < MIN_TRADES:
            verdict, reason = UNDECIDED, "fewer than 300 finished trades"
        elif all(conditions.values()):
            verdict, reason = PASS, None
        else:
            verdict, reason = FAIL, "an average net R is not above zero"
        first = [t for day in _by_day(trades) for t in day[:DAILY_ENTRIES]]
        return {
            "verdict": verdict,
            "reason": reason,
            "conditions": conditions,
            "trades": len(trades),
            "unresolved": unresolved,
            "entry_days": len(days),
            "removed_top": removed,
            **averages,
            "mean_gross_r": mean(t.gross_r for t in trades),
            "mean_cost_r": mean(t.cost_r for t in trades),
            "first_five_a_day": {
                "trades": len(first),
                "mean_net_r": mean(net[id(t)] for t in first),
            },
        }


def _by_day(trades: Sequence[Trade]) -> list[list[Trade]]:
    days: dict[int, list[Trade]] = {}
    for trade in trades:
        days.setdefault(entry_day(trade), []).append(trade)
    return list(days.values())


def costs(trade: Trade) -> dict[str, Decimal]:
    """Per unit: fee, slippage and funding paid or received."""
    turned = trade.order.price + trade.exit.price
    flows = [s.paid(trade.order.signal.side) for s in trade.settled]
    return {
        "fee": turned * FEE,
        "slippage": turned * trade.order.slippage,
        "funding_paid": sum((f for f in flows if f > 0), ZERO),
        "funding_received": -sum((f for f in flows if f < 0), ZERO),
    }


def groups(
    trades: Iterable[Trade], key: Callable[[Trade], str], value: Callable[[Trade], Decimal]
) -> dict[str, dict[str, Any]]:
    found: dict[str, list[Decimal]] = {}
    for trade in trades:
        found.setdefault(key(trade), []).append(value(trade))
    return {
        k: {"count": len(v), "sum": sum(v, ZERO), "mean": mean(v)} for k, v in sorted(found.items())
    }
