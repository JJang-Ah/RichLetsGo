"""Metadata evidence taken as one unit around the input freeze time F."""

from collections.abc import Callable, Iterable
from typing import Any

from richletsgo.backtest.codec import digest

from .contracts import (
    Contract,
    ContractId,
    coin_pool,
    ids_digest,
    is_us_stock,
    refuse_unknown,
    stock_population,
)
from .evidence import Evidence
from .guard import Client, Guard
from .rules import MINUTE, InputError

LIMIT = 30 * MINUTE
Clock = Callable[[], int]
State = tuple[str, int]  # status and end time (0 = none)
# Every documented status. Anything else, null and blank included, is unknown, not "not Trading".
STATUSES = frozenset({"PreLaunch", "PendingOpen", "Trading", "Delivering", "Closed"})
# The risk table is keyed by symbol only and answers for the latest round, never an earlier one.
LATER_ROUND: dict[str, Any] = {"rows": [], "refused": "symbol names a later round"}
CLASS = ("symbolType", "marketRegion", "contractType", "quoteCoin", "settleCoin")


def coin_bundle(client: Client, pool: dict[str, Any], clock: Clock) -> dict[str, Any]:
    """F is the end of the first pass; an equal second pass brackets every status at F."""
    still_open, closed = coin_pool(pool)
    first = clock()
    states: dict[str, State] = {}
    rows: list[dict[str, Any]] = []
    for symbol, contract in sorted(still_open.items()):
        state, item = _coin_state(client, contract, clock)
        states[symbol] = state
        included = state[0] == "Trading"
        rows.append(
            {
                "symbol": symbol,
                "launch": contract.id.launch,
                "asset": contract.asset,
                "status": state[0],
                "delist": state[1] or None,
                "included": included,
                "reason": None if included else f"status {state[0]} at F",
                "evidence_at": clock(),
                "instrument": item,
                "tiers": client.tiers(symbol) if included else None,
            }
        )
        _in_time(first, clock())
    freeze = clock()
    for symbol, contract in sorted(still_open.items()):
        if _coin_state(client, contract, clock)[0] != states[symbol]:
            raise InputError(f"{symbol} changed status around F; restart in a new database")
        _in_time(first, clock())
    rows += [
        {
            "symbol": symbol,
            "launch": contract.id.launch,
            "asset": contract.asset,
            "status": "Closed",
            "delist": contract.delist,
            "included": False,
            "reason": "closed in the published D98 pool",
            "evidence_at": None,
            "instrument": None,
            "tiers": None,
        }
        for symbol, contract in closed.items()
    ]
    rows.sort(key=lambda r: (r["symbol"], r["launch"]))
    ids = [ContractId(r["symbol"], r["launch"]) for r in rows]
    if len(set(ids)) != len(still_open) + len(closed):
        raise InputError("coin contracts are not split exactly once")
    counts: dict[str, int] = {}
    for row in rows:
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    return {
        "market": "coin",
        "pool_sha256": pool["sha256"],
        "F": freeze,
        "first_request": first,
        "second_pass_end": clock(),
        "contracts": rows,
        "status_counts": counts,
        "included_sha256": ids_digest(i for i, r in zip(ids, rows, strict=True) if r["included"]),
        "excluded_sha256": ids_digest(
            i for i, r in zip(ids, rows, strict=True) if not r["included"]
        ),
    }


def _coin_state(client: Client, contract: Contract, clock: Clock) -> tuple[State, dict[str, Any]]:
    symbol, launch = contract.id.symbol, contract.id.launch
    rows = client.coin_item(symbol)
    if len(rows) > 1:
        raise InputError(f"{symbol} returned more than one contract")
    if rows and int(rows[0]["launchTime"]) < launch:
        raise InputError(f"{symbol} listing time contradicts the pool")
    if not rows or int(rows[0]["launchTime"]) != launch:
        # Missing, or the symbol now names a later round: the old round needs its own end.
        rows = [r for r in client.coin_item(symbol, closed=True) if int(r["launchTime"]) == launch]
        if len(rows) != 1 or rows[0]["status"] != "Closed":
            raise InputError(f"{symbol} status at F is unproven")
    item = rows[0]
    status, end = _status(item), int(item["deliveryTime"])
    if status == "Trading" and end and end <= clock():
        raise InputError(f"{symbol} is Trading after its end time")
    if status == "Closed" and not launch < end <= clock():
        raise InputError(f"{symbol} is Closed without a past end time")
    return (status, end), item


def _status(row: dict[str, Any]) -> str:
    status = row.get("status")
    if not isinstance(status, str) or status not in STATUSES:
        raise InputError(f"{row.get('symbol')} has an unknown status")
    return status


def coin_contracts(
    bundle: dict[str, Any], excluded: Iterable[ContractId] = ()
) -> dict[ContractId, Contract]:
    result = {
        ContractId(r["symbol"], r["launch"]): Contract(
            ContractId(r["symbol"], r["launch"]), r["asset"]
        )
        for r in bundle["contracts"]
        if r["included"]
    }
    dropped = set(excluded)
    refuse_unknown(dropped, result)
    return {i: c for i, c in result.items() if i not in dropped}


def stock_bundle(client: Client, guard: Guard, clock: Clock) -> dict[str, Any]:
    first = clock()
    lists = {status: client.stock_list(status) for status in ("Trading", "Closed")}
    before = {status: _states(status, rows) for status, rows in lists.items()}
    if any(0 < int(r["deliveryTime"]) <= clock() for r in lists["Trading"]):
        raise InputError("a Trading stock is past its end time")
    us = {status: [r for r in rows if _maybe_us(r)] for status, rows in lists.items()}
    guard.allow_metadata(r["symbol"] for rows in us.values() for r in rows)
    latest = _latest(_id(r) for rows in lists.values() for r in rows)
    tiers = []
    for rows in us.values():
        for row in rows:
            later = int(row["launchTime"]) < latest[row["symbol"]]
            answer = LATER_ROUND if later else client.tiers(row["symbol"])
            tiers.append({"symbol": row["symbol"], "launch": int(row["launchTime"]), **answer})
            _in_time(first, clock())
    freeze = clock()
    for status in ("Trading", "Closed"):
        if _states(status, client.stock_list(status)) != before[status]:
            raise InputError(f"{status} stock list changed around F; restart in a new database")
        _in_time(first, clock())
    return {
        "market": "stock",
        "F": freeze,
        "first_request": first,
        "second_pass_end": clock(),
        "trading": us["Trading"],
        "closed": us["Closed"],
        "tiers": tiers,
        "listed": {status: len(rows) for status, rows in lists.items()},
    }


def _maybe_us(row: dict[str, Any]) -> bool:
    if any(not isinstance(row.get(name), str) or not row[name].strip() for name in CLASS):
        raise InputError(f"{row.get('symbol')} has no type, region or coin; not guessed")
    return is_us_stock(row)


def _states(status: str, rows: list[dict[str, Any]]) -> set[tuple[str, ...]]:
    """Identity, state and everything that decides membership of the US population."""
    result: set[tuple[str, ...]] = set()
    for row in rows:
        if _status(row) != status:
            raise InputError(f"{row['symbol']} is not {status} in the {status} list")
        _maybe_us(row)
        times = str(int(row["launchTime"])), str(int(row["deliveryTime"]))
        result.add((row["symbol"], *times, *(str(row[name]) for name in CLASS)))
    if len(result) != len(rows):
        raise InputError("duplicate instrument in one list")
    return result


def _id(row: dict[str, Any]) -> ContractId:
    return ContractId(row["symbol"], int(row["launchTime"]))


def _latest(ids: Iterable[ContractId]) -> dict[str, int]:
    result: dict[str, int] = {}
    for contract in ids:
        result[contract.symbol] = max(contract.launch, result.get(contract.symbol, 0))
    return result


def risk_tables(
    bundle: dict[str, Any], contracts: Iterable[ContractId]
) -> dict[ContractId, dict[str, Any] | None]:
    """The table of each stock contract itself; None when the exchange was never asked.

    Rounds known only from notices count too: an answer belongs to the latest round alone.
    """
    contracts = list(contracts)
    asked = {ContractId(r["symbol"], r["launch"]): r for r in bundle["tiers"]}
    latest = _latest([*asked, *contracts])
    return {c: LATER_ROUND if c.launch < latest[c.symbol] else asked.get(c) for c in contracts}


def stock_contracts(
    bundle: dict[str, Any], snapshot: list[dict[str, Any]], evidence: Evidence
) -> dict[ContractId, Contract]:
    return stock_population(
        bundle["trading"], bundle["closed"], snapshot, evidence.past, evidence.excluded
    )


def check_binding(bundle: dict[str, Any], evidence: Evidence) -> None:
    if evidence.bundle_sha256 != digest(bundle):
        raise InputError("evidence table was made for another metadata bundle")


def _in_time(first: int, now: int) -> None:
    if now - first > LIMIT:
        raise InputError("metadata bundle took over 30 minutes; discard it and restart")
