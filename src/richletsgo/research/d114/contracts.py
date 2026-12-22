"""Contract identities: symbol plus listing time. A relisted symbol is another contract."""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from richletsgo.backtest.codec import digest
from richletsgo.research.d98.boundaries import design_contracts

from .rules import SEAL, InputError


@dataclass(frozen=True, order=True)
class ContractId:
    symbol: str
    launch: int

    def text(self) -> str:
        return f"linear:{self.symbol}:{self.launch}"


@dataclass(frozen=True)
class Contract:
    id: ContractId
    asset: str  # normalized base asset for coins, the contract itself for stocks
    delist: int | None = None
    source: str = "instruments"

    def __post_init__(self) -> None:
        if self.delist is not None and self.delist <= self.id.launch:
            raise InputError(f"{self.id.text()} ends before it starts")

    def alive(self, at: int) -> bool:
        return self.id.launch <= at and (self.delist is None or at < self.delist)


def ids_digest(ids: Iterable[ContractId]) -> str:
    return digest(sorted(i.text() for i in ids))


def coin_pool(pool: dict[str, Any]) -> tuple[dict[str, Contract], dict[str, Contract]]:
    """(still open, already closed) D98 design contracts as recorded in the published pool."""
    still_open: dict[str, Contract] = {}
    closed: dict[str, Contract] = {}
    for symbol, row in design_contracts(pool).items():
        contract = Contract(ContractId(symbol, row["launch"]), row["key"], row["delist"], "pool")
        if row["status"] == "Closed" and contract.delist is not None:
            closed[symbol] = contract
        elif row["status"] == "Trading" and contract.delist is None:
            still_open[symbol] = contract
        else:
            raise InputError(f"{symbol} has contradictory pool status")
    return still_open, closed


def stock_population(
    trading: list[dict[str, Any]],
    closed: list[dict[str, Any]],
    snapshot: list[dict[str, Any]],
    past: Iterable[Contract],
) -> dict[ContractId, Contract]:
    """Every US stock round ever listed, from metadata plus announced earlier rounds."""
    result: dict[ContractId, Contract] = {}
    for status, rows in (("Trading", trading), ("Closed", closed)):
        for row in rows:
            if row.get("status") != status:
                raise InputError("instrument status differs from the requested list")
            if not row.get("symbolType") or not row.get("marketRegion"):
                raise InputError(f"{row.get('symbol')} has no type or region; not guessed")
            if not is_us_stock(row):
                continue
            delist = int(row["deliveryTime"]) if status == "Closed" else None
            if delist == 0:
                raise InputError(f"{row['symbol']} is closed without an end time")
            _add(result, stock_contract(row, delist))
    for contract in past:
        _add(result, contract)
    known = {ContractId(r["symbol"], int(r["launchTime"])) for r in snapshot if is_us_stock(r)}
    if missing := sorted(known - set(result)):
        raise InputError(f"preserved contracts disappeared: {[m.text() for m in missing]}")
    _check_rounds(result.values())
    return dict(sorted(result.items()))


def is_us_stock(row: dict[str, Any]) -> bool:
    return bool(
        row["symbolType"] == "stock"
        and row["marketRegion"] == "US"
        and row["contractType"] == "LinearPerpetual"
        and row["quoteCoin"] == row["settleCoin"] == "USDT"
    )


def stock_contract(row: dict[str, Any], delist: int | None) -> Contract:
    contract_id = ContractId(row["symbol"], int(row["launchTime"]))
    return Contract(contract_id, contract_id.text(), delist)


def _add(result: dict[ContractId, Contract], contract: Contract) -> None:
    old = result.get(contract.id)
    if old is not None and _end(old) != _end(contract):
        raise InputError(f"{contract.id.text()} has contradictory end times")
    if old is None:
        result[contract.id] = contract


def _end(contract: Contract) -> int | None:
    """Ends inside the seal are recorded by hand as the seal start; compare them as equal."""
    if contract.delist is not None and SEAL[0] <= contract.delist < SEAL[1]:
        return SEAL[0]
    return contract.delist


def _check_rounds(contracts: Iterable[Contract]) -> None:
    previous: Contract | None = None
    for contract in sorted(contracts, key=lambda c: c.id):
        if previous is not None and previous.id.symbol == contract.id.symbol:
            if previous.delist is None or previous.delist > contract.id.launch:
                raise InputError(f"{contract.id.symbol} rounds overlap")
        previous = contract
