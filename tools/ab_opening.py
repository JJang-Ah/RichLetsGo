"""AB-2015 candidate B rules: opening-volume breakout on US common stocks.

Data-source independent. The caller supplies point-in-time listed common stocks (delisted
ones included), keyed by a permanent ID. There is no loader and no real run yet: authorised
one-minute data from 2015 has to be chosen first.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import NamedTuple

from ab_ledger import CASH, ZERO, Costs, Day

OPENING, TAIL = 5, 5  # minutes: the first bar, and the last minutes without new entries
SLOTS, LOOKBACK = 20, 14
MIN_VOLUME, MIN_OPEN, STOP_ATR = Decimal(1_000_000), Decimal(5), Decimal("0.1")


class Minute(NamedTuple):
    """One regular-session minute that had trades; `at` counts minutes from the open."""

    at: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal


class Daily(NamedTuple):
    """One completed session in that day's own share units."""

    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    opening_volume: Decimal
    units: Decimal = Decimal(1)  # shares today's holder of one 2013 share has; 2:1 split doubles


class Pick(NamedTuple):
    id: str
    side: int  # 1 long, -1 short, 0 leaves the slot empty
    level: Decimal
    stop_distance: Decimal
    relative_volume: Decimal


class Trade(NamedTuple):
    id: str
    side: int
    entry_at: int
    entry: Decimal
    exit_at: int
    exit: Decimal
    reason: str  # "stop" or "close"


@dataclass(frozen=True)
class Session:
    day: str
    opens: datetime  # exchange-calendar times (UTC), so DST and early closes are included
    closes: datetime

    @property
    def minutes(self) -> int:
        return int((self.closes - self.opens) / timedelta(minutes=1))

    def index(self, start: datetime) -> int | None:
        """Minute number of a bar start, or None outside the regular session."""
        at = int((start - self.opens) // timedelta(minutes=1))
        return at if 0 <= at < self.minutes else None


def check_minutes(minutes: Sequence[Minute], session: Session) -> None:
    ats = [m.at for m in minutes]
    if ats != sorted(set(ats)) or (ats and not 0 <= ats[0] <= ats[-1] < session.minutes):
        raise ValueError("minutes must be unique, ordered and inside the regular session")
    for m in minutes:
        if not 0 < m.low <= min(m.open, m.close) <= max(m.open, m.close) <= m.high:
            raise ValueError(f"inconsistent bar at minute {m.at}")
        if m.volume <= 0:
            raise ValueError("a minute without trades has no bar")


def daily(minutes: Sequence[Minute], units: Decimal = Decimal(1)) -> Daily | None:
    """Summarize a completed session; None when nothing traded."""
    if not minutes:
        return None
    return Daily(
        max(m.high for m in minutes),
        min(m.low for m in minutes),
        minutes[-1].close,
        sum((m.volume for m in minutes), ZERO),
        sum((m.volume for m in minutes if m.at < OPENING), ZERO),
        units,
    )


def candidate(
    stock: str, history: Sequence[Daily | None], opening: Sequence[Minute], units: Decimal
) -> Pick | str:
    """Judge one stock from 15 completed sessions and only the first five minutes of today.

    The 15th session supplies the previous close of the oldest true range. Returns the
    exclusion reason as text when the stock does not qualify.
    """
    if any(m.at >= OPENING for m in opening):
        raise ValueError("selection may only see the first five minutes")
    past = [h for h in history[-(LOOKBACK + 1) :] if h is not None and h.volume > 0]
    if len(past) != LOOKBACK + 1:
        return "history"
    if not opening:
        return "no_opening_trade"
    recent = past[1:]
    if sum((h.volume * units / h.units for h in recent), ZERO) / LOOKBACK < MIN_VOLUME:
        return "volume"
    if opening[0].open < MIN_OPEN:
        return "price"
    usual = sum((h.opening_volume * units / h.units for h in recent), ZERO) / LOOKBACK
    if usual <= 0:
        return "opening_history"
    relative = sum((m.volume for m in opening), ZERO) / usual
    if relative < 1:
        return "relative_volume"
    ranges = ZERO
    for before, h in zip(past, recent, strict=False):
        scale, previous = h.units / units, before.close * before.units / units
        high, low = h.high * scale, h.low * scale
        ranges += max(high - low, abs(high - previous), abs(low - previous))
    distance = ranges / LOOKBACK * STOP_ATR
    if distance <= 0:
        return "zero_range"
    first, last = opening[0].open, opening[-1].close
    side = (last > first) - (last < first)
    level = max(m.high for m in opening) if side >= 0 else min(m.low for m in opening)
    return Pick(stock, side, level, distance, relative)


def rank(picks: Sequence[Pick]) -> list[Pick]:
    """The 20 slots. A flat first bar keeps its slot empty and nothing moves up."""
    return sorted(picks, key=lambda p: (-p.relative_volume, p.id))[:SLOTS]


def play(pick: Pick, minutes: Sequence[Minute], session: Session) -> Trade | str | None:
    """One entry at most. None: no trigger. "stuck": the position could not be closed."""
    if pick.side == 0:
        return None
    side, entry, stop, entry_at = pick.side, ZERO, ZERO, -1
    for m in minutes:
        if m.at < OPENING:
            continue
        # `best` / `worst` are the favourable and adverse extremes for this side.
        best, worst = (m.high, m.low) if side > 0 else (m.low, m.high)
        if entry_at < 0:
            if m.at >= session.minutes - TAIL:
                return None
            if (best - pick.level) * side < 0:
                continue
            entry = max(pick.level, m.open) if side > 0 else min(pick.level, m.open)
            entry_at, stop = m.at, entry - side * pick.stop_distance
            fill = stop  # same minute: assume the stop came after the entry
        else:
            fill = min(stop, m.open) if side > 0 else max(stop, m.open)
        if (worst - stop) * side <= 0:
            return Trade(pick.id, side, entry_at, entry, m.at, fill, "stop")
    if entry_at < 0:
        return None
    last = minutes[-1]
    if last.at < session.minutes - TAIL:
        return "stuck"
    return Trade(pick.id, side, entry_at, entry, session.minutes - 1, last.close, "close")


class Outcome(NamedTuple):
    day: str
    trades: tuple[Trade, ...]
    excluded: dict[str, int]
    unresolved: tuple[str, ...]  # any entry holds the verdict of candidate B


def trade_day(
    session: Session,
    history: Mapping[str, Sequence[Daily | None]],
    today: Mapping[str, Sequence[Minute]],
    units: Mapping[str, Decimal],
    unverified: frozenset[str] = frozenset(),
) -> Outcome:
    """`history` holds every stock listed today; `unverified` has unexplained data gaps."""
    picks, excluded = [], {}
    for stock in sorted(history):
        minutes = today.get(stock, ())
        check_minutes(minutes, session)
        opening = [m for m in minutes if m.at < OPENING]
        found = candidate(stock, history[stock], opening, units.get(stock, Decimal(1)))
        if isinstance(found, str):
            excluded[found] = excluded.get(found, 0) + 1
        else:
            picks.append(found)
    trades, unresolved = [], sorted(unverified & history.keys())
    for pick in rank(picks):
        result = play(pick, today[pick.id], session)
        if isinstance(result, Trade):
            trades.append(result)
        elif result is not None:
            unresolved.append(pick.id)
    return Outcome(session.day, tuple(trades), excluded, tuple(unresolved))


def account(outcomes: Sequence[Outcome], costs: Costs) -> list[Day]:
    """Compound equal 1/20 slots on the previous equity. Everything is flat at the close, so
    overnight funding is zero. Borrow fees and short bans are not modelled."""
    equity, days = CASH, []
    for outcome in outcomes:
        row = Day(outcome.day, equity)
        base = equity
        for t in outcome.trades if base > 0 else ():
            quantity = base / SLOTS / t.entry
            notional = quantity * (t.entry + t.exit)
            row.fee += notional * costs.fee
            row.slippage += notional * costs.slippage
            row.traded += notional
            row.exposure += quantity * t.entry
            row.fills += 2
            equity += t.side * quantity * (t.exit - t.entry) - notional * costs.trade
        row.equity = row.cash = equity
        days.append(row)
    return days
