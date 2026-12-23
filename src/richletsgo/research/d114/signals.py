"""One signal pass per contract. Both gates start from the same orders (M2-15 section 3)."""

from collections import Counter, deque
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, localcontext
from typing import Any

from .budget import funding_budget
from .contracts import Contract
from .evidence import Evidence
from .model import CONTEXT, COST_SHARE, Bar, Feed, Order, Session, Signal, down, up
from .rules import DAY, EMA_BARS, FIVE, HOUR, MIN_TURNOVER, InputError, Market, Span, ceil_to
from .selection import month_turnover
from .settlements import window_changes
from .specs import Spec

QUARTER = 3 * FIVE
WATCHED = 3  # five-minute bars after the pullback bar
FAST, SLOW = 20, 50
SLIPPAGE = (  # D99 grade by daily turnover, highest first
    (Decimal(200_000_000), Decimal("0.0005")),
    (Decimal(50_000_000), Decimal("0.0010")),
    (Decimal(20_000_000), Decimal("0.0015")),
    (MIN_TURNOVER, Decimal("0.0025")),
)

type Week = tuple[int, int, int]  # segment index, W, weekly rank


@dataclass(frozen=True)
class Reject:
    signal: Signal
    reason: str
    order: Order | None = None  # present once the price rules were known


@dataclass
class Scan:
    orders: list[Order] = field(default_factory=list)
    rejects: list[Reject] = field(default_factory=list)
    counts: Counter[str] = field(default_factory=Counter)


@dataclass(frozen=True)
class Setup:
    side: int
    at: int
    high: Decimal
    low: Decimal


def ema(closes: Sequence[Decimal], n: int) -> Decimal:
    """Seeded with the mean of the first n closes of the window, then updated in time order."""
    alpha = Decimal(2) / (n + 1)
    keep = 1 - alpha
    value = sum(closes[:n], Decimal(0)) / n
    for close in closes[n:]:
        value = alpha * close + keep * value
    return value


def trend(closes: Sequence[Decimal]) -> int:
    """+1 when close > EMA20 > EMA50, -1 when reversed, otherwise 0."""
    fast = ema(closes, FAST)
    close = closes[-1]
    if close == fast:
        return 0
    side = 1 if close > fast else -1
    return side if side * (fast - ema(closes, SLOW)) > 0 else 0


def slippage(daily: Decimal) -> Decimal | None:
    return next((rate for floor, rate in SLIPPAGE if daily >= floor), None)


class Windows:
    """Latest completed 15- and 60-minute closes of one contract."""

    def __init__(self) -> None:
        self.quarters: deque[Decimal] = deque(maxlen=EMA_BARS)
        self.hours: deque[Decimal] = deque(maxlen=EMA_BARS)
        self.trend: int | None = None  # None until 120 hours are complete

    def close_hour(self, close: Decimal, judged: bool) -> None:
        self.hours.append(close)
        self.trend = None
        if judged:
            self.refresh()

    def refresh(self) -> None:
        if len(self.hours) == EMA_BARS:
            self.trend = trend(list(self.hours))


def scan(
    contract: Contract,
    spans: Iterable[Span],
    weeks: Sequence[Week],
    calendar: Callable[[int], Sequence[Session]],
    market: Market,
    evidence: Evidence,
    feed: Feed,
    spec: Spec,
) -> Scan:
    """Walk every session of the collected spans; judge only sessions of selected weeks."""
    result = Scan()
    with localcontext(CONTEXT):
        for start, end in spans:
            # Another span means bars in between were never read: windows start over.
            windows = Windows()
            index = market.segments.index(market.segment_of(start, end))
            trade = market.segments[index].trade
            for session in calendar(index):
                if session.end <= start or session.start >= end:
                    continue
                week = next(
                    (w for w in weeks if w[0] == index and w[1] <= session.day < w[1] + 7 * DAY),
                    None,
                )
                judged = week is not None and trade[0] <= session.day < trade[1]
                bars = feed.bars(contract.id, max(session.start, start), min(session.end, end))
                _check_absent(contract, session, (start, end), bars, evidence)
                bars = evidence.tradable(contract.id, bars)
                if judged:
                    windows.refresh()
                for signal in _session(
                    contract, session, bars, windows, week if judged else None, result.counts
                ):
                    _price(signal, contract, bars, market, evidence, feed, spec, result)
    return result


def _check_absent(
    contract: Contract, session: Session, span: Span, bars: dict[int, Bar], evidence: Evidence
) -> None:
    """The audit already proved this; a hole found here must still stop the run."""
    for at in range(max(session.start, span[0]), min(session.end, span[1]), FIVE):
        if at not in bars and not evidence.halted(contract.id, at, at + FIVE):
            raise InputError(f"{contract.id.text()} has an unproven missing bar {at}")


def _session(
    contract: Contract,
    session: Session,
    bars: dict[int, Bar],
    windows: Windows,
    week: Week | None,
    counts: Counter[str],
) -> Iterator[Signal]:
    """Breakouts of one session. Setups never outlive the session or an absent bar."""
    setup: Setup | None = None
    for at in range(session.start, session.end, FIVE):
        end = at + FIVE
        bar = bars.get(at)
        if bar is None and setup is not None:
            counts["setup_dropped_by_halt"] += 1
            setup = None
        if (end - session.start) % HOUR == 0:
            whole = _whole(bars, end, HOUR)
            if whole is not None:
                windows.close_hour(whole[3], week is not None)
        # The older setup is judged before a new one that completes at the same time.
        if setup is not None and bar is not None:
            assert week is not None
            level = setup.high if setup.side > 0 else setup.low
            if setup.side * (bar[3] - level) > 0:
                if windows.trend == setup.side:
                    yield Signal(
                        contract.id,
                        *week,
                        setup.side,
                        setup.at,
                        end,
                        session,
                        setup.high,
                        setup.low,
                        bar[3],
                    )
                else:
                    counts["trend_lost_at_breakout"] += 1
                setup = None
            elif end == setup.at + WATCHED * FIVE:
                counts["no_breakout"] += 1
                setup = None
        if (end - session.start) % QUARTER == 0:
            quarter = _whole(bars, end, QUARTER)
            if quarter is not None:
                windows.quarters.append(quarter[3])
            if week is not None and end < session.end:
                found = _setup(quarter, end, windows, counts)
                if found is not None:
                    setup = found


def _setup(quarter: Bar | None, end: int, windows: Windows, counts: Counter[str]) -> Setup | None:
    counts["quarters"] += 1
    if quarter is None:
        counts["halted_quarter"] += 1
        return None
    if len(windows.quarters) < EMA_BARS or len(windows.hours) < EMA_BARS:
        counts["not_ready"] += 1
        return None
    if not windows.trend:
        counts["no_trend"] += 1
        return None
    side = windows.trend
    _, high, low, close = quarter
    touched = low if side > 0 else high
    # Only a bar whose extreme and close can lie on both sides of the average needs the average.
    if side * (close - touched) <= 0:
        counts["no_pullback"] += 1
        return None
    average = ema(list(windows.quarters), FAST)
    if side * (touched - average) > 0 or side * (close - average) <= 0:
        counts["no_pullback"] += 1
        return None
    counts["setups"] += 1
    return Setup(side, end, high, low)


def _whole(bars: dict[int, Bar], end: int, width: int) -> Bar | None:
    parts = [bars.get(at) for at in range(end - width, end, FIVE)]
    whole = [p for p in parts if p is not None]
    if len(whole) < len(parts):
        return None
    return whole[0][0], max(p[1] for p in whole), min(p[2] for p in whole), whole[-1][3]


def _price(
    signal: Signal,
    contract: Contract,
    bars: dict[int, Bar],
    market: Market,
    evidence: Evidence,
    feed: Feed,
    spec: Spec,
    result: Scan,
) -> None:
    result.counts["breakouts"] += 1
    found = price_order(signal, contract, bars.get(signal.at), market, evidence, feed, spec)
    if isinstance(found, Order):
        result.orders.append(found)
    else:
        result.rejects.append(found)
        result.counts[f"rejected_{found.reason}"] += 1


def price_order(
    signal: Signal,
    contract: Contract,
    entry: Bar | None,
    market: Market,
    evidence: Evidence,
    feed: Feed,
    spec: Spec,
) -> Order | Reject:
    side, at = signal.side, signal.at
    if at >= signal.session.flat:
        return Reject(signal, "late")
    if entry is None or evidence.touches_halt(contract.id, at, at + FIVE):
        return Reject(signal, "halted")
    price, step = entry[0], spec.tick(signal.reference)
    stop = down(signal.low, step) - step if side > 0 else up(signal.high, step) + step
    distance = side * (price - stop)
    if distance <= 0:
        return Reject(signal, "stop_crossed")
    aim = price + 2 * side * distance
    if stop <= 0 or aim <= 0:
        return Reject(signal, "invalid_price")
    target = down(aim, step) if side > 0 else up(aim, step)
    if target <= 0 or side * (target - price) <= 0:
        return Reject(signal, "invalid_price")
    hour = at // HOUR * HOUR
    first = hour - 31 * DAY
    if first < max(ceil_to(contract.id.launch, HOUR), market.segments[signal.segment].data[0]):
        return Reject(signal, "short_history")
    hours = feed.hourly(contract.id, first, hour - DAY)
    daily = month_turnover(hours, contract.id, first, evidence) / 30
    slip = slippage(daily)
    if slip is None:
        return Reject(signal, "low_turnover")
    changes = window_changes(
        evidence.funding_changes.get(contract.id, []), market.segments, signal.segment
    )
    funding = funding_budget(
        feed.funding(contract.id, signal.segment),
        changes,
        side,
        price,
        at,
        signal.session.flat,
        evidence.halts.get(contract.id, []),
    )
    if funding is None:
        return Reject(signal, "funding_unproven")
    used = spec.substitutes & {"tickSize"}
    order = Order(signal, price, stop, target, distance, hour, daily, slip, *funding, used)
    if order.cost > COST_SHARE * distance:
        return Reject(signal, "cost", order)
    return order


def scan_facts(result: Scan) -> dict[str, Any]:
    return {"accepted": len(result.orders), **dict(sorted(result.counts.items()))}
