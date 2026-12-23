"""Weekly lists from completed 30-day turnover. Uses nothing that happened at or after W."""

from collections import Counter
from collections.abc import Callable, Iterable
from decimal import Decimal, localcontext
from typing import Any

from .contracts import Contract, ContractId
from .evidence import Evidence
from .rules import DAY, HOUR, MIN_TURNOVER, InputError, Market, ceil_to

Hourly = Callable[[ContractId, int, int], dict[int, str]]


def month_turnover(
    hours: dict[int, str], contract: ContractId, start: int, evidence: Evidence
) -> Decimal:
    """Sum of 720 completed hours. A missing hour counts as zero only inside an announced halt."""
    total = Decimal(0)
    for hour in range(start, start + 30 * DAY, HOUR):
        text = hours.get(hour)
        if text is None:
            if not evidence.halted(contract, hour, hour + HOUR):
                raise InputError(f"{contract.text()} has an unproven missing hour {hour}")
            continue
        value = Decimal(text)
        if value < 0:
            raise InputError(f"{contract.text()} has negative turnover at {hour}")
        total += value
    return total


def first_hours(
    market: Market, contracts: Iterable[Contract], hourly: Hourly
) -> dict[ContractId, int]:
    """First traded hour of contracts whose listing time precedes their first bar.

    Only the unbroken gap from the listing itself, inside one allowed window, is history that does
    not exist yet. Any later missing hour stays an error unless a halt was announced.
    """
    result = {}
    for contract in contracts:
        listed = ceil_to(contract.id.launch, HOUR)
        for segment in market.segments:
            if segment.data[0] <= listed < segment.data[1]:
                hours = hourly(contract.id, listed, min(listed + 30 * DAY, segment.data[1]))
                if hours and min(hours) > listed:
                    result[contract.id] = min(hours)
    return result


def weekly_lists(
    market: Market, contracts: Iterable[Contract], hourly: Hourly, evidence: Evidence
) -> list[dict[str, Any]]:
    weeks = market.weeks()
    rejected: list[Counter[str]] = [Counter() for _ in weeks]
    ranked: list[list[tuple[Decimal, Contract]]] = [[] for _ in weeks]
    with localcontext() as context:
        context.prec = 50
        for contract in sorted(contracts, key=lambda c: c.id):
            for segment in market.segments:
                todo = []
                for index, (owner, week) in enumerate(weeks):
                    if owner is not segment:
                        continue
                    reason = _ineligible(contract, week, evidence)
                    if reason:
                        rejected[index][reason] += 1
                    else:
                        todo.append((index, week))
                if not todo:
                    continue
                first, last = todo[0][1] - 30 * DAY, todo[-1][1]
                market.segment_of(first, last)
                hours = hourly(contract.id, first, last)
                for index, week in todo:
                    total = month_turnover(hours, contract.id, week - 30 * DAY, evidence)
                    if total < 30 * MIN_TURNOVER:
                        rejected[index]["low_turnover"] += 1
                    else:
                        ranked[index].append((total, contract))
        return [
            _week(market, segment, week, rows, reasons)
            for (segment, week), rows, reasons in zip(weeks, ranked, rejected, strict=True)
        ]


def _ineligible(contract: Contract, week: int, evidence: Evidence) -> str | None:
    if not contract.alive(week):
        return "not_trading"
    if evidence.halted(contract.id, week, week + 1):
        return "halted"
    # The listing day itself is partial, so all 30 UTC days must start after listing.
    if contract.begin > week - 30 * DAY:
        return "short_history"
    return None


def _week(
    market: Market,
    segment: Any,
    week: int,
    rows: list[tuple[Decimal, Contract]],
    rejected: Counter[str],
) -> dict[str, Any]:
    rows.sort(key=lambda r: (-r[0], r[1].id))
    selected: list[dict[str, Any]] = []
    assets: set[str] = set()
    for total, contract in rows:
        if contract.asset in assets:
            rejected["duplicate_asset"] += 1
            continue
        assets.add(contract.asset)
        if len(selected) < market.slots:
            selected.append(
                {
                    "rank": len(selected) + 1,
                    "symbol": contract.id.symbol,
                    "launch": contract.id.launch,
                    "asset": contract.asset,
                    "turnover_30d": total,
                }
            )
    return {
        "week": week,
        "segment": market.segments.index(segment),
        "eligible": len(rows),
        "selected": selected,
        "vacant": market.slots - len(selected),
        "rejected": dict(sorted(rejected.items())),
    }


def selected_weeks(lists: list[dict[str, Any]]) -> dict[ContractId, list[tuple[int, int]]]:
    """Contract -> [(segment index, W)] in time order."""
    result: dict[ContractId, list[tuple[int, int]]] = {}
    for row in lists:
        for item in row["selected"]:
            key = ContractId(item["symbol"], item["launch"])
            result.setdefault(key, []).append((row["segment"], row["week"]))
    return dict(sorted(result.items()))
