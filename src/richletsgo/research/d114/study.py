"""Frozen inputs to verdict: signals once, gate 1, then gate 2 only when it is allowed."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from . import bundle as metadata
from . import gate1
from .account import Result, simulate
from .account import judge as judge_account
from .collect import signal_spans
from .contracts import Contract, ContractId
from .d98 import D98Source
from .evidence import Evidence
from .model import Bar, Feed, Session, exact, sessions
from .pipeline import hourly_source
from .rules import FIVE, SNAPSHOT_AT, InputError, Market
from .selection import selected_weeks
from .signals import Scan, Week, scan
from .specs import (
    Reference,
    Spec,
    audited_sources,
    build_spec,
    reference_tier,
    split_factor,
)
from .store import Store

Progress = Callable[[str], None]


class MarketFeed:
    """Reads only this market's frozen database (and the verified D98 hours for coins)."""

    def __init__(
        self,
        market: Market,
        store: Store,
        d98: D98Source | None,
        substitutes: frozenset[tuple[ContractId, int]] = frozenset(),
    ) -> None:
        self.market = market
        self.store = store
        self.d98 = d98
        self.hours = hourly_source(store, d98)
        self.substitutes = substitutes
        self.settled: dict[tuple[ContractId, int], list[tuple[int, Decimal]]] = {}

    def bars(self, contract: ContractId, start: int, end: int) -> dict[int, Bar]:
        return {
            row[0]: (Decimal(row[1]), Decimal(row[2]), Decimal(row[3]), Decimal(row[4]))
            for row in self.store.rows("trade5", contract, start, end)
        }

    def hourly(self, contract: ContractId, start: int, end: int) -> dict[int, str]:
        self.market.segment_of(start, end)
        return self.hours(contract, start, end)

    def funding(self, contract: ContractId, segment: int) -> list[tuple[int, Decimal]]:
        key = contract, segment
        if key not in self.settled:
            span = self.market.segments[segment].data
            rows = (
                self.store.rows("funding", contract, *span)
                if self.d98 is None
                else self.d98.funding(contract, *span)
            )
            self.settled[key] = [(at, Decimal(rate)) for at, rate in rows]
        return self.settled[key]

    def mark(self, contract: ContractId, at: int) -> tuple[Decimal, bool]:
        row = next(self.store.rows("mark5", contract, at, at + FIVE), None)
        if row is not None:
            return Decimal(row[1]), False
        if (contract, at) not in self.substitutes:
            raise InputError(f"{contract.text()} has no settlement mark at {at}")
        row = next(self.store.rows("trade5", contract, at, at + FIVE), None)
        if row is None:
            raise InputError(f"{contract.text()} has no substitute for its mark at {at}")
        return Decimal(row[1]), True


@dataclass(frozen=True)
class Inputs:
    market: Market
    contracts: Mapping[ContractId, Contract]
    selection: Mapping[str, Any]
    evidence: Evidence
    feed: Feed
    specs: Mapping[ContractId, Spec]  # selected contracts only
    reference: Reference | None  # closed-stock risk reference; coins never have one
    audit: Mapping[str, Any]
    calendars: tuple[tuple[Session, ...], ...]

    def calendar(self, segment: int) -> Sequence[Session]:
        return self.calendars[segment]


@dataclass
class Outcome:
    scans: dict[ContractId, Scan] = field(default_factory=dict)
    followed: dict[ContractId, gate1.Followed] = field(default_factory=dict)
    gate1: dict[str, Any] = field(default_factory=dict)
    account: Result | None = None
    gate2: dict[str, Any] | None = None
    gate2_reason: str | None = None

    @property
    def verdict(self) -> str:
        if self.gate1["verdict"] != gate1.PASS:
            return str(self.gate1["verdict"])
        return gate1.UNDECIDED if self.gate2 is None else str(self.gate2["verdict"])


@exact
def load_inputs(
    store: Store,
    contracts: Mapping[ContractId, Contract],
    evidence: Evidence,
    audit: Mapping[str, Any],
    regular: Sequence[Sequence[Any]],
    d98: D98Source | None = None,
    snapshot: Sequence[Mapping[str, Any]] = (),
) -> Inputs:
    """`audit` is the body of the input audit; undecided inputs never reach the strategy."""
    market = store.market
    if audit["status"] != "READY" or audit["market"] != market.name:
        raise InputError("the input audit is not READY for this market")
    bundle, selection = store.document("bundle"), store.document("selection")
    chosen = selected_weeks(selection["weeks"])
    sources = audited_sources(audit)
    copies = {ContractId(r["symbol"], int(r["launchTime"])): r for r in snapshot}
    reference = None
    if market.name == "coin":
        rows = {ContractId(r["symbol"], r["launch"]): r for r in bundle["contracts"]}
        live = {c: rows[c]["instrument"] for c in chosen}
        tables = {c: rows[c]["tiers"] for c in chosen}
    else:
        listed = {
            ContractId(r["symbol"], int(r["launchTime"])): r
            for r in (*bundle["trading"], *bundle["closed"])
        }
        live = {c: listed.get(c) for c in chosen}
        tables = metadata.risk_tables(bundle, contracts)
        reference = reference_tier(market, contracts, tables)
    specs = {}
    for contract_id in chosen:
        contract = contracts[contract_id]
        until = min(bundle["F"], contract.delist or bundle["F"])
        specs[contract_id] = build_spec(
            contract,
            live[contract_id],
            tables[contract_id],
            copies.get(contract_id),
            sources,
            reference or Reference((), None),
            split_factor(evidence.splits.get(contract_id, []), SNAPSHOT_AT, until),
        )
    marks = frozenset(
        (ContractId(symbol, int(launch)), row["at"])
        for row in audit["closed_stock_substitutes"]
        if row["kind"] == "missing_mark"
        for _, symbol, launch in [row["contract"].split(":")]
    )
    return Inputs(
        market,
        contracts,
        selection,
        evidence,
        MarketFeed(market, store, d98, marks),
        specs,
        reference,
        audit,
        tuple(tuple(sessions(market, segment, regular)) for segment in market.segments),
    )


def ranked_weeks(selection: Mapping[str, Any]) -> dict[ContractId, list[Week]]:
    result: dict[ContractId, list[Week]] = {}
    for row in selection["weeks"]:
        for item in row["selected"]:
            key = ContractId(item["symbol"], item["launch"])
            result.setdefault(key, []).append((row["segment"], row["week"], item["rank"]))
    return dict(sorted(result.items()))


@exact
def run(inputs: Inputs, progress: Progress = lambda _: None) -> Outcome:
    result = Outcome()
    market = inputs.market
    weeks = ranked_weeks(inputs.selection)
    for number, (contract_id, listed) in enumerate(weeks.items(), 1):
        contract = inputs.contracts[contract_id]
        spans = signal_spans(market, contract, [w[:2] for w in listed], inputs.evidence)
        found = scan(
            contract,
            spans,
            listed,
            inputs.calendar,
            market,
            inputs.evidence,
            inputs.feed,
            inputs.specs[contract_id],
        )
        result.scans[contract_id] = found
        result.followed[contract_id] = gate1.follow(found.orders, inputs.feed, inputs.evidence)
        progress(f"signals {number}/{len(weeks)}")
    trades = [t for f in result.followed.values() for t in f.trades]
    unresolved = sum(len(f.unresolved) for f in result.followed.values())
    result.gate1 = gate1.judge(trades, unresolved)
    if result.gate1["verdict"] != gate1.PASS:
        result.gate2_reason = f"gate 1 is {result.gate1['verdict']}"
        return result
    if inputs.audit["gate2_inputs"] != "READY":
        result.gate2_reason = "order rules needed by the account are unproven"
        return result
    orders = sorted(
        (o for s in result.scans.values() for o in s.orders),
        key=lambda o: (o.signal.at, o.signal.rank, o.signal.contract),
    )
    progress("account")
    try:
        result.account = simulate(
            market, inputs.calendar, orders, inputs.specs, inputs.feed, inputs.evidence
        )
    except InputError as exc:
        result.gate2_reason = str(exc)
        return result
    result.gate2 = judge_account(market, result.account)
    return result
