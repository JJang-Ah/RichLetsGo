"""Input checks finished before any signal exists. Reports name places, never prices."""

from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from decimal import Decimal, InvalidOperation
from itertools import chain
from typing import Any

from richletsgo.backtest.codec import digest

from .collect import hourly_spans, signal_spans, trade_spans
from .contracts import Contract, ContractId
from .evidence import Evidence, FundingChange
from .rules import DAY, FIVE, HOUR, Market, Span, ceil_to
from .store import Store

EIGHT = 8 * HOUR
Candles = Callable[[ContractId, int, int], dict[int, tuple[str, ...]]]
Problem = dict[str, Any]
SPEC = {
    "priceFilter": ("tickSize",),
    "lotSizeFilter": ("qtyStep", "minOrderQty", "minNotionalValue", "maxMktOrderQty"),
    "leverageFilter": ("minLeverage", "maxLeverage", "leverageStep"),
}
TIER = ("riskLimitValue", "maintenanceMargin", "maxLeverage")


def missing_bars(
    store: Store,
    series: str,
    contract: ContractId,
    spans: Iterable[Span],
    width: int,
    evidence: Evidence,
) -> tuple[list[Problem], int]:
    """(unproven gaps, bars absent inside announced halts)."""
    problems: list[Problem] = []
    halted = 0
    for start, end in spans:
        have = set(store.times(series, contract, start, end))
        for at in range(start, end, width):
            if at in have:
                continue
            if evidence.halted(contract, at, at + width):
                halted += 1
            elif problems and problems[-1]["end"] == at:
                problems[-1]["end"] = at + width
            else:
                problems.append(_problem(f"missing_{series}", contract, at, end=at + width))
    return problems, halted


def bad_bars(
    store: Store, series: str, contract: ContractId, spans: Iterable[Span]
) -> list[Problem]:
    problems = []
    for start, end in spans:
        for at, *texts in store.rows(series, contract, start, end):
            open_, high, low, close, volume, turnover = map(Decimal, texts)
            if (
                low <= 0
                or not low <= min(open_, close) <= max(open_, close) <= high
                or volume < 0
                or turnover < 0
            ):
                problems.append(_problem(f"invalid_{series}", contract, at))
    return problems


def compare_hours(
    store: Store, contract: ContractId, spans: Iterable[Span], candles: Candles
) -> tuple[list[Problem], Counter[str]]:
    """Whole five-minute hours against D98: OHLC must match exactly, volume is only counted."""
    problems: list[Problem] = []
    counts: Counter[str] = Counter()
    for start, end in spans:
        reference = candles(contract, start // HOUR * HOUR, end)
        hour: list[tuple[Any, ...]] = []
        current = -1
        for row in chain(store.rows("trade5", contract, start, end), [(end + HOUR,)]):
            if row[0] // HOUR != current:
                if len(hour) == 12:
                    at = current * HOUR
                    counts["compared"] += 1
                    if at not in reference:
                        problems.append(_problem("missing_d98_hour", contract, at))
                    else:
                        _compare(problems, counts, contract, at, hour, reference[at])
                hour, current = [], row[0] // HOUR
            hour.append(row)
    return problems, counts


def missing_grade_hours(
    contract: ContractId, evaluated: Iterable[Span], candles: Candles, evidence: Evidence
) -> list[Problem]:
    """D99 reads [H-31d, H-1d) at every signal, also after the weekly list was made."""
    problems = []
    for start, end in evaluated:
        first = max(start - 31 * DAY, ceil_to(contract.launch, HOUR))
        have = candles(contract, first, end - DAY)
        problems += [
            _problem("missing_d98_hour", contract, at)
            for at in range(first, end - DAY, HOUR)
            if at not in have and not evidence.halted(contract, at, at + HOUR)
        ]
    return problems


def _compare(
    problems: list[Problem],
    counts: Counter[str],
    contract: ContractId,
    at: int,
    hour: list[tuple[Any, ...]],
    expected: tuple[str, ...],
) -> None:
    columns = [list(map(Decimal, column)) for column in list(zip(*hour, strict=True))[1:]]
    made = (columns[0][0], max(columns[1]), min(columns[2]), columns[3][-1])
    want = tuple(map(Decimal, expected))
    if made != want[:4]:
        problems.append(_problem("hour_conflict", contract, at))
    counts["volume_differs"] += sum(columns[4]) != want[4]
    counts["turnover_differs"] += sum(columns[5]) != want[5]


def funding_gaps(
    times: list[int],
    contract: ContractId,
    evidence: Evidence,
    relevant: list[Span],
) -> tuple[list[Problem], list[Problem]]:
    """(unproven gaps, interval transitions) per M2-15 A15, near the selected weeks."""
    problems: list[Problem] = []
    transitions: list[Problem] = []
    gaps = [b - a for a, b in zip(times, times[1:], strict=False)]
    changes = evidence.funding_changes.get(contract, [])
    for i, gap in enumerate(gaps):
        start, end = times[i], times[i + 1]
        if not any(a - DAY < end and start < b for a, b in relevant):
            continue
        before = gaps[i - 1] if i else None
        after = gaps[i + 1] if i + 1 < len(gaps) else None
        if gap <= EIGHT and gap in (before, after):
            continue
        entry = _problem("funding_gap", contract, start, end=end)
        if _announced(changes, start, end) or evidence.touches_halt(contract, start, end):
            transitions.append(entry | {"announced": True})
        elif (
            gap <= EIGHT
            and before is not None
            and after is not None
            and before != after
            and gap <= max(before, after)
            and end % after == 0
        ):
            transitions.append(entry | {"announced": False})
        else:
            problems.append(entry)
    return problems, transitions


def _announced(changes: list[FundingChange], start: int, end: int) -> bool:
    return any(start < c.first == end for c in changes)


def uncovered_ends(times: list[int], contract: ContractId, relevant: list[Span]) -> list[Problem]:
    """Every selected span needs settlements up to its edges, not only between known ones."""
    problems = []
    for start, end in relevant:
        inside = [t for t in times if t < end]
        if not inside or end - inside[-1] > EIGHT:
            at = inside[-1] if inside else start
            problems.append(_problem("funding_tail", contract, at, end=end))
        elif inside[0] > start + EIGHT:
            problems.append(_problem("funding_head", contract, start, end=inside[0]))
    return problems


def spec_gaps(instrument: dict[str, Any] | None, tiers: dict[str, Any] | None) -> dict[str, str]:
    """Missing specification field -> which verdict it blocks (common rules section 3)."""
    result = {}
    for group, names in SPEC.items():
        for name in names:
            if not _positive(((instrument or {}).get(group) or {}).get(name)):
                result[name] = "market" if name == "tickSize" else "gate2"
    rows = (tiers or {}).get("rows") or []
    if not rows or any(not _positive(row.get(name)) for row in rows for name in TIER):
        result["risk_tiers"] = "gate2"
    return result


def _positive(value: Any) -> bool:
    try:
        return value is not None and Decimal(str(value)).is_finite() and Decimal(str(value)) > 0
    except InvalidOperation:
        return False


def audit_inputs(
    market: Market,
    store: Store,
    contracts: Mapping[ContractId, Contract],
    weeks: Mapping[ContractId, list[tuple[int, int]]],
    evidence: Evidence,
    settlements: Callable[[ContractId], list[int]],
    specs: Mapping[ContractId, tuple[dict[str, Any] | None, dict[str, Any] | None]],
    candles: Candles | None,
) -> dict[str, Any]:
    if (market.name == "coin") != (candles is not None):
        raise ValueError("only coins are compared with the D98 hours")
    problems: list[Problem] = []
    transitions: list[Problem] = []
    gate2: list[dict[str, Any]] = []
    substitutes: list[dict[str, Any]] = []
    counts: Counter[str] = Counter()
    for contract_id, listed in weeks.items():
        contract = contracts[contract_id]
        closed_stock = market.name == "stock" and contract.delist is not None
        spans = signal_spans(market, contract, listed, evidence)
        evaluated = trade_spans(market, contract, listed)
        found, halted = missing_bars(store, "trade5", contract_id, spans, FIVE, evidence)
        problems += found + bad_bars(store, "trade5", contract_id, spans)
        counts["halted_trade5"] += halted
        if candles is not None:
            found, compared = compare_hours(store, contract_id, spans, candles)
            problems += found + missing_grade_hours(contract_id, evaluated, candles, evidence)
            counts += compared
        times = settlements(contract_id)
        for segment in market.segments:
            # Never join settlements over the sealed range.
            part = [t for t in times if segment.data[0] <= t < segment.data[1]]
            spans = [s for s in evaluated if segment.data[0] <= s[0] < segment.data[1]]
            found, changed = funding_gaps(part, contract_id, evidence, spans)
            problems += found + uncovered_ends(part, contract_id, spans)
            transitions += changed
        for start, end in evaluated:
            due = [t for t in times if start <= t < end]
            counts["settlements"] += len(due)
            have = set(store.times("mark5", contract_id, start, end))
            for at in due:
                if at in have:
                    continue
                entry = _problem("missing_mark", contract_id, at)
                (substitutes if closed_stock else problems).append(entry)
        for name, blocks in spec_gaps(*specs[contract_id]).items():
            entry = {"kind": "missing_spec", "contract": contract_id.text(), "field": name}
            if closed_stock:
                substitutes.append(entry)
            else:
                (problems if blocks == "market" else gate2).append(entry)
    if market.name == "stock":
        for contract_id, contract in contracts.items():
            spans = hourly_spans(market, contract)
            found, halted = missing_bars(store, "trade60", contract_id, spans, HOUR, evidence)
            problems += found + bad_bars(store, "trade60", contract_id, spans)
            counts["halted_trade60"] += halted
    counts["identical_duplicates"] = sum(p["duplicates"] for p in store.pages())
    body = {
        "market": market.name,
        "status": "READY" if not problems else "INPUT_UNDECIDED",
        "gate2_inputs": "READY" if not gate2 else "UNDECIDED",
        "problems": problems,
        "gate2_problems": gate2,
        "closed_stock_substitutes": substitutes,
        "funding_transitions": transitions,
        "counts": dict(sorted(counts.items())),
        "contracts": len(weeks),
        "data_hash": store.data_hash(),
    }
    return {"body": body, "sha256": digest(body)}


def _problem(kind: str, contract: ContractId, at: int, **extra: int) -> Problem:
    return {"kind": kind, "contract": contract.text(), "at": at, **extra}
