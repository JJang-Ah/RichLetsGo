"""Settlement completeness (M2-15 A15). Notices decide first; neighbours only estimate the rest.

Every call covers one allowed window, so no gap is ever measured across the seal.
"""

from collections.abc import Iterable
from typing import Any

from .contracts import ContractId
from .evidence import Evidence, FundingChange
from .rules import DAY, HOUR, Segment, Span, ceil_to

EIGHT = 8 * HOUR
Problem = dict[str, Any]


def problem(kind: str, contract: ContractId, at: int, **extra: int) -> Problem:
    return {"kind": kind, "contract": contract.text(), "at": at, **extra}


def window_changes(
    changes: Iterable[FundingChange], segments: tuple[Segment, ...], index: int
) -> list[FundingChange]:
    """A notice from before the seal proves nothing after it: later changes may be sealed."""
    floor = segments[index - 1].data[1] if index else 0
    return [c for c in changes if c.effective >= floor]


def check_settlements(
    times: list[int],
    contract: ContractId,
    evidence: Evidence,
    changes: list[FundingChange],
    relevant: list[Span],
) -> tuple[list[Problem], list[Problem]]:
    """(problems, notes) near `relevant`. Notes list what was accepted without exact proof."""
    cuts = [_cut(c) for c in changes]
    free = [t for t in times if not cuts or t < cuts[0]]
    problems, notes = _estimated(free, contract, evidence, relevant, cuts[0] if cuts else None)
    gaps = _gaps(free)
    previous = (free[-1], min(gaps[-2:])) if gaps else None
    for i, change in enumerate(changes):
        stop = cuts[i + 1] if i + 1 < len(cuts) else None
        due: set[int] = set()
        actual: set[int] = set()
        for start, end in relevant:
            end = end if stop is None else min(end, stop)
            first = change.first + ceil_to(max(start - DAY - change.first, 0), change.interval)
            due.update(range(first, end, change.interval))
            actual.update(t for t in times if max(start - DAY, cuts[i]) <= t < end)
        for at in sorted(due - actual):
            found = notes if evidence.halted(contract, at, at + 1) else problems
            found.append(problem("funding_missing", contract, at))
        problems += [problem("funding_unexpected", contract, t) for t in sorted(actual - due)]
        if previous is not None:
            last, step = previous
            if change.first - last > max(step, change.interval) and _near(
                relevant, last, change.first
            ):
                step = min(step, change.interval)
                halted = _halted(evidence, contract, range(last + step, change.first, step))
                (notes if halted else problems).append(
                    problem("funding_gap", contract, last, end=change.first)
                )
        if stop is not None and change.first < stop:
            whole = (stop - 1 - change.first) // change.interval
            previous = change.first + whole * change.interval, change.interval
    return problems, notes


def _cut(change: FundingChange) -> int:
    """Where the notice takes over. An old settlement exactly at the effective time still counts."""
    return change.effective + 1 if change.effective < change.first else change.first


def _estimated(
    times: list[int],
    contract: ContractId,
    evidence: Evidence,
    relevant: list[Span],
    limit: int | None,
) -> tuple[list[Problem], list[Problem]]:
    problems: list[Problem] = []
    notes: list[Problem] = []
    gaps = _gaps(times)
    outlier = -2
    for i, gap in enumerate(gaps):
        start, end = times[i], times[i + 1]
        if not _near(relevant, start, end):
            continue
        before = gaps[i - 1] if i else None
        after = gaps[i + 1] if i + 1 < len(gaps) else None
        if gap <= EIGHT and gap in (before, after):
            if before not in (None, gap) and outlier != i - 1:
                notes.append(problem("interval_estimated", contract, start, end=end))
            continue
        outlier = i
        step = min((g for g in (before, after) if g is not None), default=gap)
        if gap > step and gap % step == 0:
            if _halted(evidence, contract, range(start + step, end, step)):
                notes.append(problem("funding_halted", contract, start, end=end))
                continue
        if (
            before is not None
            and after is not None
            and before != after
            and gap <= min(EIGHT, max(before, after))
            and end % after == 0
        ):
            notes.append(problem("interval_estimated", contract, start, end=end))
        else:
            problems.append(problem("funding_gap", contract, start, end=end))
    for start, end in relevant:
        edge = end if limit is None else min(end, limit)
        if start >= edge:
            continue
        known = [t for t in times if t < edge]
        if not known or known[0] > start:
            problems.append(problem("funding_head", contract, start, end=edge))
        if not known or times[-1] >= edge:
            continue
        recent = _gaps(known)[-2:]
        due = range(known[-1] + min(recent), edge, min(recent)) if recent else None
        if due is None or (due and not _halted(evidence, contract, due)):
            problems.append(problem("funding_tail", contract, known[-1], end=edge))
        elif due:
            notes.append(problem("funding_halted", contract, known[-1], end=edge))
    return problems, notes


def _gaps(times: list[int]) -> list[int]:
    return [b - a for a, b in zip(times, times[1:], strict=False)]


def _near(relevant: list[Span], start: int, end: int) -> bool:
    return any(a - DAY < end and start < b for a, b in relevant)


def _halted(evidence: Evidence, contract: ContractId, due: range) -> bool:
    """Every absent settlement must itself fall inside an announced halt."""
    return bool(due) and all(evidence.halted(contract, t, t + 1) for t in due)
