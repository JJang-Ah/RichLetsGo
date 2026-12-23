"""Funding known before an entry (common rules section 4.5, M2-15 B5 and B6)."""

from bisect import bisect_left
from collections.abc import Sequence
from decimal import Decimal

from .evidence import FundingChange
from .model import ZERO
from .settlements import cut_of


def expected_settlements(
    past: Sequence[int], changes: Sequence[FundingChange], at: int, until: int
) -> tuple[int, ...] | None:
    """Settlements expected in (at, until]; None when the schedule is unproven at `at`.

    `past` holds only settlements before `at`; `changes` only those of the same window.
    """
    known = [c for c in changes if c.published < at]
    started = [c for c in known if c.effective < at]
    pending = [c for c in known if c.effective >= at]
    since = [t for t in past[-2:] if not started or t >= started[-1].first]
    if len(since) == 2:
        anchor, step = since[1], since[1] - since[0]
    elif started:
        anchor, step = started[-1].first, started[-1].interval
    else:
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
) -> tuple[Decimal, tuple[int, ...]] | None:
    """(budget of one settlement per unit, expected settlements), or None when unproven."""
    known = history[: bisect_left(history, at, key=lambda row: row[0])]
    due = expected_settlements([t for t, _ in known[-2:]], changes, at, until)
    if due is None:
        return None
    if not due:
        return ZERO, ()
    if not known:
        return None
    return price * max(ZERO, side * known[-1][1]), due
