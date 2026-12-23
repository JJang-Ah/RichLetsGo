"""Hand-checked table: halts, splits, funding changes, earlier rounds, items without a copy.

Only the listed fields are accepted, so no price, volume, turnover or funding rate can enter.
"""

import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from richletsgo.backtest.codec import digest

from .contracts import Contract, ContractId
from .rules import FIVE, HOUR, ITEMS, SEAL, InputError, Market, Span, merge

SCHEMA = "D114-evidence-v1"
TOP = {
    "schema",
    "market",
    "bundle_sha256",
    "checked_at",
    "covered",
    "procedure",
    "sources_checked",
    "halts",
    "splits",
    "funding_changes",
    "past_contracts",
    "no_copies",
    "reclassified",
}
FIELDS: dict[str, dict[str, type]] = {
    "halts": {"start": int, "end": int},
    "splits": {"effective": int, "new": int, "old": int},
    "funding_changes": {"published": int, "effective": int, "interval": int, "first": int},
    "past_contracts": {"delist": int, "type": str, "region": str},
    "no_copies": {"item": str},
    "reclassified": {"type": str, "region": str},
}
TIMES = ("start", "end", "effective", "published", "first", "delist")


@dataclass(frozen=True)
class FundingChange:
    published: int
    effective: int
    interval: int
    first: int


@dataclass(frozen=True)
class Evidence:
    sha256: str
    bundle_sha256: str
    halts: dict[ContractId, list[Span]] = field(default_factory=dict)
    splits: dict[ContractId, list[tuple[int, int, int]]] = field(default_factory=dict)
    funding_changes: dict[ContractId, list[FundingChange]] = field(default_factory=dict)
    past: tuple[Contract, ...] = ()
    # Items for which every preserved copy of that contract was searched without success.
    no_copies: dict[ContractId, frozenset[str]] = field(default_factory=dict)
    # Preserved US stocks that the exchange now lists under another class.
    reclassified: frozenset[ContractId] = frozenset()

    def halted(self, contract: ContractId, start: int, end: int) -> bool:
        """True only when an announced halt covers all of [start, end)."""
        return any(a <= start and end <= b for a, b in self.halts.get(contract, []))

    def touches_halt(self, contract: ContractId, start: int, end: int) -> bool:
        return any(a < end and start < b for a, b in self.halts.get(contract, []))

    def tradable[T](self, contract: ContractId, bars: dict[int, T]) -> dict[int, T]:
        """Five-minute bars usable for signals and fills.

        The exchange may serve bars during an announced halt. They stay in the raw data, but a bar
        that a halt touches, even partly, is treated like an absent one by the strategy.
        """
        if contract not in self.halts:
            return bars
        return {t: b for t, b in bars.items() if not self.touches_halt(contract, t, t + FIVE)}


def load_evidence(path: Path, market: Market) -> Evidence:
    return parse_evidence(json.loads(path.read_text(encoding="utf-8")), market)


def parse_evidence(value: dict[str, Any], market: Market) -> Evidence:
    if set(value) != TOP or value["schema"] != SCHEMA or value["market"] != market.name:
        raise InputError("unexpected evidence table layout")
    if not value["checked_at"] or not value["procedure"] or not value["sources_checked"]:
        raise InputError("evidence table is not filled in")
    checked = int(datetime.fromisoformat(value["checked_at"]).timestamp() * 1000)
    first, last = value["covered"]
    if first > market.segments[0].data[0] or last < market.segments[-1].data[1] or checked < last:
        raise InputError("evidence does not cover the whole input range")
    halts: dict[ContractId, list[Span]] = {}
    splits: dict[ContractId, list[tuple[int, int, int]]] = {}
    changes: dict[ContractId, list[FundingChange]] = {}
    past = []
    no_copies: dict[ContractId, frozenset[str]] = {}
    moved = set()
    for kind, types in FIELDS.items():
        for row in value[kind]:
            contract = _checked(kind, row, types, market)
            if kind == "halts":
                halts.setdefault(contract, []).append((row["start"], row["end"]))
            elif kind == "splits":
                splits.setdefault(contract, []).append((row["effective"], row["new"], row["old"]))
            elif kind == "funding_changes":
                known = changes.setdefault(contract, [])
                if any(c.effective == row["effective"] for c in known):
                    raise InputError(f"{contract.text()} has two funding changes at one time")
                known.append(
                    FundingChange(row["published"], row["effective"], row["interval"], row["first"])
                )
            elif kind == "no_copies":
                no_copies[contract] = no_copies.get(contract, frozenset()) | {row["item"]}
            elif kind == "reclassified":
                moved.add(contract)
            else:
                past.append(Contract(contract, contract.text(), row["delist"], "notice"))
    return Evidence(
        digest(value),
        value["bundle_sha256"],
        {k: merge(v) for k, v in halts.items()},
        {k: sorted(v) for k, v in splits.items()},
        {k: sorted(v, key=lambda c: (c.effective, c.published)) for k, v in changes.items()},
        tuple(past),
        no_copies,
        frozenset(moved),
    )


def _checked(kind: str, row: dict[str, Any], types: dict[str, type], market: Market) -> ContractId:
    if set(row) != {"symbol", "launch", "notice", *types}:
        raise InputError(f"{kind} row has missing or forbidden fields")
    expected = {"symbol": str, "launch": int, "notice": str, **types}
    if any(type(row[name]) is not kind_ for name, kind_ in expected.items()):
        raise InputError(f"{kind} row has a wrong value type")
    if not row["symbol"] or not row["notice"]:
        raise InputError(f"{kind} row needs a contract and a notice id")
    # Inside the D104 seal only split notices may be recorded (common rules section 2).
    if market.name == "stock" and kind != "splits":
        # An end exactly at the seal start lies outside: a halt end is exclusive, and an end
        # inside the seal is recorded as its start.
        for name in TIMES:
            late = 1 if name in ("end", "delist") else 0
            if name in types and SEAL[0] + late <= row[name] < SEAL[1]:
                raise InputError(f"{kind} row reaches into the sealed range")
        pair = {"halts": ("start", "end"), "funding_changes": ("effective", "first")}.get(kind)
        if pair and row[pair[0]] < SEAL[0] and SEAL[1] <= row[pair[1]]:
            raise InputError(f"{kind} row crosses the sealed range")
    if kind == "halts" and not row["start"] < row["end"]:
        raise InputError("halt must end after it starts")
    if kind == "splits" and (row["new"] < 1 or row["old"] < 1 or row["new"] == row["old"]):
        raise InputError("split ratio must be two different positive integers")
    if kind == "funding_changes" and (
        row["interval"] <= 0
        or row["interval"] % HOUR
        or row["first"] % FIVE
        or row["first"] < row["effective"]
    ):
        raise InputError("invalid funding interval change")
    if kind == "no_copies" and (market.name != "stock" or row["item"] not in ITEMS):
        raise InputError("missing copies are recorded per item for US stocks only")
    if kind == "reclassified" and (
        market.name != "stock"
        or not row["type"]
        or not row["region"]
        or (row["type"], row["region"]) == ("stock", "US")
    ):
        raise InputError("a reclassified US stock needs its new class")
    if kind == "past_contracts" and (
        market.name != "stock" or row["type"] != "stock" or row["region"] != "US"
    ):
        raise InputError("earlier rounds are recorded for US stocks only")
    return ContractId(row["symbol"], row["launch"])
