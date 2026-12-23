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
    """Notices of one window. One from before the seal proves nothing after it, nor the reverse."""
    floor = segments[index - 1].data[1] if index else 0
    return [c for c in changes if floor <= c.effective < segments[index].data[1]]


def check_settlements(
    times: list[int],
    contract: ContractId,
    evidence: Evidence,
    changes: list[FundingChange],
    relevant: list[Span],
    auto: Span = (0, 0),
) -> tuple[list[Problem], list[Problem]]:
    """(problems, notes) near `relevant`. Notes list what was accepted without exact proof.

    Each span sees only the settlements and the notices before its own end, so nothing later can
    change the verdict on an earlier span. History before its start is kept.

    During `auto` the exchange changed intervals without notices. A notice then proves only its
    first two settlements, and one from before `auto` only the time before it.
    """
    problems: list[Problem] = []
    notes: list[Problem] = []
    for span in relevant:
        settled = [t for t in times if t < span[1]]
        known = [c for c in changes if c.effective < span[1]]
        for total, found in zip(
            (problems, notes),
            _check_span(settled, contract, evidence, known, span, auto),
            strict=True,
        ):
            total += [entry for entry in found if entry not in total]
    return problems, notes


def _check_span(
    times: list[int],
    contract: ContractId,
    evidence: Evidence,
    changes: list[FundingChange],
    span: Span,
    auto: Span,
) -> tuple[list[Problem], list[Problem]]:
    start, end = span
    cuts = [cut_of(c) for c in changes]
    free = [t for t in times if not cuts or t < cuts[0]]
    problems, notes = _estimated(free, contract, evidence, span, cuts[0] if cuts else None)
    gaps = _gaps(free)
    previous = (free[-1], min(gaps[-2:])) if gaps else None
    for i, (change, cut) in enumerate(zip(changes, cuts, strict=True)):
        limit = min([end, *cuts[i + 1 : i + 2]])
        stop = limit
        if change.effective < auto[1]:
            stop = min(limit, max(auto[0], change.first + change.interval + 1))
        first = change.first + ceil_to(max(start - DAY - change.first, 0), change.interval)
        due = set(range(first, stop, change.interval))
        actual = {t for t in times if max(start - DAY, cut) <= t < stop}
        for at in sorted(due - actual):
            found = notes if evidence.halted(contract, at, at + 1) else problems
            found.append(problem("funding_missing", contract, at))
        problems += [problem("funding_unexpected", contract, t) for t in sorted(actual - due)]
        # The hand-over is compared only up to the end of the span.
        until = min(change.first, end)
        if previous is not None:
            last, step = previous
            if until - last > max(step, change.interval) and _near(span, last, until):
                step = min(step, change.interval)
                halted = _halted(evidence, contract, range(last + step, until, step))
                (notes if halted else problems).append(
                    problem("funding_gap", contract, last, end=until)
                )
        if change.first < stop:
            whole = (stop - 1 - change.first) // change.interval
            previous = change.first + whole * change.interval, change.interval
        if max(start, stop) < limit:
            free = [t for t in times if change.first <= t < limit]
            rest = max(start, stop), end
            found, noted = _estimated(free, contract, evidence, rest, limit, stop)
            problems += found
            notes += noted
            if gaps := _gaps(free):
                previous = free[-1], min(gaps[-2:])
    return problems, notes


def cut_of(change: FundingChange) -> int:
    """Where the notice takes over. An old settlement exactly at the effective time still counts."""
    return change.effective + 1 if change.effective < change.first else change.first


def _estimated(
    times: list[int],
    contract: ContractId,
    evidence: Evidence,
    span: Span,
    limit: int | None,
    ruled: int = 0,
) -> tuple[list[Problem], list[Problem]]:
    """`times` holds nothing at or after the end of the span, nor after `limit`.

    Gaps ending before `ruled` were already checked against a notice and only serve as neighbours.
    """
    problems: list[Problem] = []
    notes: list[Problem] = []
    gaps = _gaps(times)
    outlier = -2
    for i, gap in enumerate(gaps):
        start, end = times[i], times[i + 1]
        if end < ruled or not _near(span, start, end):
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
    edge = span[1] if limit is None else min(span[1], limit)
    if span[0] >= edge:
        return problems, notes
    if not times or times[0] > span[0]:
        problems.append(problem("funding_head", contract, span[0], end=edge))
    if times:
        recent = gaps[-2:]
        due = range(times[-1] + min(recent), edge, min(recent)) if recent else None
        if due is None or (due and not _halted(evidence, contract, due)):
            problems.append(problem("funding_tail", contract, times[-1], end=edge))
        elif due:
            notes.append(problem("funding_halted", contract, times[-1], end=edge))
    return problems, notes


def _gaps(times: list[int]) -> list[int]:
    return [b - a for a, b in zip(times, times[1:], strict=False)]


def _near(span: Span, start: int, end: int) -> bool:
    return span[0] - DAY < end and start < span[1]


def _halted(evidence: Evidence, contract: ContractId, due: range) -> bool:
    """Every absent settlement must itself fall inside an announced halt."""
    return bool(due) and all(evidence.halted(contract, t, t + 1) for t in due)
