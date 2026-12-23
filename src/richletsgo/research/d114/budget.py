"""Funding known before an entry (common rules section 4.5, M2-15 B5, B6 and B6-1)."""

from bisect import bisect_left
from collections.abc import Sequence
from decimal import Decimal

from .evidence import FundingChange
from .model import ZERO
from .rules import Span
from .settlements import cut_of


def observed_interval(
    times: Sequence[int], halts: Sequence[Span], announced: int | None
) -> int | None:
    """Latest interval shown by two settlements in a row, else the announced one.

    A gap in which an expected settlement fell inside a halt skips a settlement. It says nothing
    about the interval, so the one known before it stays.
    """

    def touched(a: int, b: int) -> bool:
        return any(start < b and a + 1 < end for start, end in halts)

    def skipped(a: int, b: int, step: int) -> bool:
        return any(start <= t < end for t in range(a + step, b, step) for start, end in halts)

    # Everything before the latest gap without a halt is irrelevant.
    first = next((i for i in range(len(times) - 2, 0, -1) if not touched(*times[i : i + 2])), 0)
    step = announced
    for a, b in zip(times[first:], times[first + 1 :], strict=False):
        if not touched(a, b) or (step is not None and not skipped(a, b, step)):
            step = b - a
    return step


def expected_settlements(
    past: Sequence[int],
    changes: Sequence[FundingChange],
    at: int,
    until: int,
    halts: Sequence[Span] = (),
) -> tuple[int, ...] | None:
    """Settlements expected in (at, until]; None when the schedule is unproven at `at`.

    `past` holds only settlements before `at`; `changes` only those of the same window. Without
    halts its last two settlements are enough.
    """
    known = [c for c in changes if c.published < at]
    started = [c for c in known if c.effective < at]
    pending = [c for c in known if c.effective >= at]
    if started:
        since = [t for t in past if t >= started[-1].first]
        anchor, step = started[-1].first, started[-1].interval
    else:
        since, step = list(past), None
    if len(since) > 1:
        anchor, step = since[-1], observed_interval(since, halts, step)
    if step is None:
        return None
    result: list[int] = []
    for i in range(len(pending) + 1):
        stop = min(until + 1, cut_of(pending[i])) if i < len(pending) else until + 1
        first = anchor + max((at - anchor) // step + 1, 0) * step
        result += range(first, stop, step)
        if stop > until:
            break
        anchor, step = pending[i].first, pending[i].interval
    return tuple(result)


def funding_budget(
    history: Sequence[tuple[int, Decimal]],
    changes: Sequence[FundingChange],
    side: int,
    price: Decimal,
    at: int,
    until: int,
    halts: Sequence[Span] = (),
) -> tuple[Decimal, tuple[int, ...]] | None:
    """(budget of one settlement per unit, expected settlements), or None when unproven."""
    known = history[: bisect_left(history, at, key=lambda row: row[0])]
    recent = [t for t, _ in (known if halts else known[-2:])]
    due = expected_settlements(recent, changes, at, until, halts)
    if due is None:
        return None
    if not due:
        return ZERO, ()
    if not known:
        return None
    return price * max(ZERO, side * known[-1][1]), due
