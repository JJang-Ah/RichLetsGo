"""Frozen order rules per contract, with the fixed substitutes of closed US stocks (section 3)."""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from .audit import TIER, item_states
from .contracts import Contract, ContractId, ids_digest
from .rules import RISK_TIERS, SPEC, InputError, Market

BPS = Decimal("0.0001")
MIN_NOTIONAL, MAX_NOTIONAL = Decimal(10), Decimal(5000)
MAX_LEVERAGE = 5
# How a split ratio k = new/old changes a value taken before the split.
DIVIDED, MULTIPLIED = (
    frozenset({"tickSize"}),
    frozenset({"qtyStep", "minOrderQty", "maxMktOrderQty"}),
)
LEVERAGE = {
    "minLeverage": Decimal(1),
    "maxLeverage": Decimal(MAX_LEVERAGE),
    "leverageStep": Decimal(1),
}


@dataclass(frozen=True)
class Tier:
    cap: Decimal
    margin: Decimal  # maintenance margin rate m
    leverage: Decimal


@dataclass(frozen=True)
class Spec:
    """`values` holds proven items; `substitutes` names items to derive from the signal price."""

    values: Mapping[str, Decimal]
    tiers: tuple[Tier, ...]
    substitutes: frozenset[str] = frozenset()
    factor: Decimal = Decimal(1)  # split factor applied to preserved values
    preserved: frozenset[str] = frozenset()

    def tick(self, reference: Decimal) -> Decimal:
        if "tickSize" in self.substitutes:
            return power_of_ten(reference * BPS)
        return self._value("tickSize")

    def at(self, reference: Decimal) -> dict[str, Decimal]:
        """Every order rule for one signal, fixed until its exit."""
        result = dict(self.values)
        for name in self.substitutes & LEVERAGE.keys():
            result[name] = LEVERAGE[name]
        result["tickSize"] = self.tick(reference)
        if "qtyStep" in self.substitutes:
            result["qtyStep"] = inverse_power_of_ten(reference)
        unit = reference * result.get("qtyStep", Decimal(0))
        if "minNotionalValue" in self.substitutes:
            result["minNotionalValue"] = MIN_NOTIONAL
        if "minOrderQty" in self.substitutes:
            whole, rest = divmod(MIN_NOTIONAL, unit)
            result["minOrderQty"] = result["qtyStep"] * (whole + (1 if rest else 0))
        if "maxMktOrderQty" in self.substitutes:
            result["maxMktOrderQty"] = result["qtyStep"] * (MAX_NOTIONAL // unit)
        missing = {name for names in SPEC.values() for name in names} - result.keys()
        if missing or not self.tiers:
            raise InputError(f"order rules are unproven: {sorted(missing) or RISK_TIERS}")
        return result

    def _value(self, name: str) -> Decimal:
        if name not in self.values:
            raise InputError(f"{name} is unproven")
        return self.values[name]


def power_of_ten(value: Decimal) -> Decimal:
    """Smallest integer power of ten at or above a positive value, by comparison only."""
    result = Decimal(1).scaleb(value.adjusted())
    return result if result >= value else result.scaleb(1)


def inverse_power_of_ten(price: Decimal) -> Decimal:
    """Smallest power of ten h with h * price >= 1 USDT, without a rounded division."""
    result = Decimal(1).scaleb(-price.adjusted() - 1)
    return result if result * price >= 1 else result.scaleb(1)


def risk_tiers(rows: Iterable[Mapping[str, Any]]) -> tuple[Tier, ...]:
    tiers = sorted(
        (Tier(*(Decimal(str(row[name])) for name in TIER)) for row in rows), key=lambda t: t.cap
    )
    if any(a.cap == b.cap for a, b in zip(tiers, tiers[1:], strict=False)):
        raise InputError("two risk tiers share one limit")
    return tuple(tiers)


@dataclass(frozen=True)
class Reference:
    """The single tier used when a closed stock has no risk table of its own."""

    contracts: tuple[ContractId, ...]
    tier: Tier | None

    def body(self) -> dict[str, Any]:
        return {
            "contracts": [c.text() for c in self.contracts],
            "sha256": ids_digest(self.contracts),
            "tier": self.tier,
        }


def reference_tier(
    market: Market,
    contracts: Mapping[ContractId, Contract],
    tables: Mapping[ContractId, dict[str, Any] | None],
) -> Reference:
    """Worst value of each column over the lowest tiers of every stock with a real, whole table."""
    lowest = {}
    for contract_id, contract in sorted(contracts.items()):
        overlaps = any(
            contract_id.launch < s.trade[1]
            and (contract.delist is None or contract.delist > s.trade[0])
            for s in market.segments
        )
        table = tables[contract_id]
        if overlaps and item_states(None, table)[RISK_TIERS] == "valid":
            assert table is not None
            lowest[contract_id] = risk_tiers(table["rows"])[0]
    if not lowest:
        return Reference((), None)
    tiers = lowest.values()
    return Reference(
        tuple(lowest),
        Tier(
            min(t.cap for t in tiers),
            max(t.margin for t in tiers),
            min(*(t.leverage for t in tiers), Decimal(MAX_LEVERAGE)),
        ),
    )


def split_factor(splits: Sequence[tuple[int, int, int]], since: int, until: int) -> Decimal:
    """New shares per old share between a preserved copy and the freeze (or the contract's end)."""
    result = Decimal(1)
    for effective, new, old in splits:
        if since < effective <= until:
            result = result * new / old
    return result


@dataclass(frozen=True)
class Sources:
    """What the reviewed input audit allowed for each contract; nothing else may be filled in."""

    preserved: Mapping[ContractId, frozenset[str]] = field(default_factory=dict)
    substitutes: Mapping[ContractId, frozenset[str]] = field(default_factory=dict)


def audited_sources(audit: Mapping[str, Any]) -> Sources:
    def group(rows: Iterable[Mapping[str, Any]]) -> dict[ContractId, frozenset[str]]:
        found: dict[ContractId, set[str]] = {}
        for row in rows:
            if "item" in row:
                _, symbol, launch = row["contract"].split(":")
                found.setdefault(ContractId(symbol, int(launch)), set()).add(row["item"])
        return {k: frozenset(v) for k, v in found.items()}

    return Sources(group(audit["preserved_specs"]), group(audit["closed_stock_substitutes"]))


def build_spec(
    contract: Contract,
    instrument: Mapping[str, Any] | None,
    table: Mapping[str, Any] | None,
    copy: Mapping[str, Any] | None,
    sources: Sources,
    reference: Reference,
    factor: Decimal = Decimal(1),
) -> Spec:
    """Current values first, then the preserved copy in current units, then named substitutes."""
    preserved = sources.preserved.get(contract.id, frozenset())
    substitutes = sources.substitutes.get(contract.id, frozenset())
    if contract.delist is None and preserved | substitutes:
        raise InputError(f"{contract.id.text()} still trades and may not be substituted")
    states = item_states(dict(instrument or {}), dict(table) if table is not None else None)
    values = {}
    for group, names in SPEC.items():
        for name in names:
            if states[name] == "valid" and instrument is not None:
                values[name] = Decimal(str(instrument[group][name]))
            elif name in preserved and copy is not None:
                values[name] = _in_new_units(name, Decimal(str(copy[group][name])), factor)
    tiers: tuple[Tier, ...] = ()
    if states[RISK_TIERS] == "valid" and table is not None:
        tiers = risk_tiers(table["rows"])
    elif RISK_TIERS in substitutes and reference.tier is not None:
        tiers = (reference.tier,)
    used = frozenset(substitutes - values.keys())
    return Spec(values, tiers, used, factor if preserved else Decimal(1), preserved)


def _in_new_units(name: str, value: Decimal, factor: Decimal) -> Decimal:
    if name in DIVIDED:
        return value / factor
    return value * factor if name in MULTIPLIED else value
