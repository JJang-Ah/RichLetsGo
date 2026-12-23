"""Input checks finished before any signal exists. Reports name places, never prices."""

from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from itertools import chain
from typing import Any

from richletsgo.backtest.codec import digest

from .collect import hourly_spans, signal_spans, trade_spans
from .contracts import Contract, ContractId
from .evidence import Evidence
from .rules import DAY, FIVE, HOUR, MARK, RISK_TIERS, SPEC, Market, Span, ceil_to
from .settlements import Problem, check_settlements, problem, window_changes
from .store import Store

Candles = Callable[[ContractId, int, int], dict[int, tuple[str, ...]]]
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
                problems.append(problem(f"missing_{series}", contract, at, end=at + width))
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
                problems.append(problem(f"invalid_{series}", contract, at))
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
                        problems.append(problem("missing_d98_hour", contract, at))
                    else:
                        _compare(problems, counts, contract, at, hour, reference[at])
                hour, current = [], row[0] // HOUR
            hour.append(row)
    return problems, counts


def missing_grade_hours(
    contract: Contract, evaluated: Iterable[Span], candles: Candles, evidence: Evidence
) -> list[Problem]:
    """D99 reads [H-31d, H-1d) at every signal, also after the weekly list was made."""
    problems = []
    for start, end in evaluated:
        first = max(start - 31 * DAY, ceil_to(contract.begin, HOUR))
        have = candles(contract.id, first, end - DAY)
        problems += [
            problem("missing_d98_hour", contract.id, at)
            for at in range(first, end - DAY, HOUR)
            if at not in have and not evidence.halted(contract.id, at, at + HOUR)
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
        problems.append(problem("hour_conflict", contract, at))
    counts["volume_differs"] += sum(columns[4]) != want[4]
    counts["turnover_differs"] += sum(columns[5]) != want[5]


def item_states(instrument: dict[str, Any] | None, tiers: dict[str, Any] | None) -> dict[str, str]:
    """Item -> valid, absent, invalid or unasked. Only a normal answer can prove absence."""
    result = {}
    for group, names in SPEC.items():
        fields = (instrument or {}).get(group)
        for name in names:
            if fields is None:
                result[name] = "absent"
            elif isinstance(fields, dict):
                result[name] = _state(fields.get(name))
            else:
                result[name] = "invalid"
    if tiers is None:
        result[RISK_TIERS] = "unasked"
    else:
        found = {_state(row.get(name)) for row in tiers["rows"] for name in TIER} or {"absent"}
        result[RISK_TIERS] = next(s for s in ("invalid", "absent", "valid") if s in found)
    return result


def _state(value: Any) -> str:
    if value is None or value == "":
        return "absent"
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return "invalid"
    return "valid" if number.is_finite() and number > 0 else "invalid"


@dataclass
class Findings:
    problems: list[Problem] = field(default_factory=list)  # the market stays undecided
    gate2: list[Problem] = field(default_factory=list)  # only the account gate stays undecided
    substitutes: list[Problem] = field(default_factory=list)  # closed stocks, absence proven
    preserved: list[Problem] = field(default_factory=list)  # closed stocks, value from a copy


def check_items(
    contract: Contract,
    live: dict[str, str],
    copy: dict[str, Any] | None,
    evidence: Evidence,
    found: Findings,
) -> None:
    """Common rules section 3: the latest value, then a preserved copy, then the substitute."""
    copied = item_states(copy, {"rows": []})
    searched = evidence.no_copies.get(contract.id, frozenset())
    for item, state in live.items():
        if state == "valid":
            continue
        entry = {"contract": contract.id.text(), "item": item}
        blocked = found.problems if item == "tickSize" else found.gate2
        if state == "invalid":
            found.problems.append({"kind": "invalid_spec", **entry})
        elif contract.delist is None:
            blocked.append({"kind": "missing_spec", **entry})
        elif copied[item] == "invalid" or (copied[item] == "valid" and item in searched):
            found.problems.append({"kind": "copy_conflict", **entry})
        elif copied[item] == "valid":
            found.preserved.append({"kind": "preserved_spec", **entry})
        elif state == "absent" and item in searched:
            found.substitutes.append({"kind": "missing_spec", **entry})
        else:
            blocked.append({"kind": "unproven_absence", **entry})


def check_marks(
    store: Store,
    contract: Contract,
    due: list[int],
    asked: list[Span],
    evidence: Evidence,
    closed_stock: bool,
    found: Findings,
) -> None:
    """Every settlement needs a positive mark open, or for closed stocks a proven substitute."""
    for at in due:
        mark = _open(store, "mark5", contract.id, at)
        if mark is not None:
            if mark <= 0:
                found.problems.append(problem("invalid_mark", contract.id, at))
            continue
        trade = _open(store, "trade5", contract.id, at) if closed_stock else None
        if not closed_stock or not any(first <= at <= last for first, last in asked):
            found.problems.append(problem("missing_mark", contract.id, at))
        elif trade is None or trade <= 0:
            found.problems.append(problem("missing_mark_substitute", contract.id, at))
        elif MARK not in evidence.no_copies.get(contract.id, ()):
            found.problems.append(problem("unproven_absence", contract.id, at) | {"item": MARK})
        else:
            found.substitutes.append(problem("missing_mark", contract.id, at))


def _open(store: Store, series: str, contract: ContractId, at: int) -> Decimal | None:
    row = next(store.rows(series, contract, at, at + FIVE), None)
    return None if row is None else Decimal(row[1])


def audit_inputs(
    market: Market,
    store: Store,
    contracts: Mapping[ContractId, Contract],
    weeks: Mapping[ContractId, list[tuple[int, int]]],
    evidence: Evidence,
    settlements: Callable[[ContractId, Span], list[int]],
    specs: Mapping[ContractId, tuple[dict[str, Any] | None, dict[str, Any] | None]],
    copies: Mapping[ContractId, dict[str, Any]],
    candles: Candles | None,
) -> dict[str, Any]:
    if (market.name == "coin") != (candles is not None):
        raise ValueError("only coins are compared with the D98 hours")
    checked = Findings()
    problems = checked.problems
    notes: list[Problem] = []
    asked: dict[str, list[Span]] = {}
    for page in store.pages():
        if page["series"] == "mark5":
            asked.setdefault(page["contract"], []).append((page["first"], page["last"]))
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
            problems += found + missing_grade_hours(contract, evaluated, candles, evidence)
            counts += compared
        for index, segment in enumerate(market.segments):
            # Read and judged window by window: never one query or gap over the sealed range.
            near = [s for s in evaluated if segment.data[0] <= s[0] < segment.data[1]]
            if not near:
                continue
            times = settlements(contract_id, segment.data)
            known = evidence.funding_changes.get(contract_id, [])
            changes = window_changes(known, market.segments, index)
            found, noted = check_settlements(
                times, contract_id, evidence, changes, near, market.auto
            )
            problems += found
            notes += noted
            due = [t for t in times if any(a <= t < b for a, b in near)]
            counts["settlements"] += len(due)
            pages = asked.get(contract_id.text(), [])
            check_marks(store, contract, due, pages, evidence, closed_stock, checked)
        live = item_states(*specs[contract_id])
        check_items(contract, live, copies.get(contract_id), evidence, checked)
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
        "gate2_inputs": "READY" if not checked.gate2 else "UNDECIDED",
        "problems": problems,
        "gate2_problems": checked.gate2,
        "closed_stock_substitutes": checked.substitutes,
        "preserved_specs": checked.preserved,
        "funding_notes": notes,
        "counts": dict(sorted(counts.items())),
        "contracts": len(weeks),
        "later_starts": {c.text(): x.start for c, x in contracts.items() if x.start > c.launch},
        "data_hash": store.data_hash(),
    }
    return {"body": body, "sha256": digest(body)}
