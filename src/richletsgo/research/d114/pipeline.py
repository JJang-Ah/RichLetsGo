"""Market steps in order. Each step reads only its own market's database."""

from collections.abc import Callable
from typing import Any

from richletsgo.backtest.codec import digest

from . import bundle as metadata
from .audit import audit_inputs
from .collect import Collector, funding_spans, hourly_spans, signal_spans, trade_spans
from .contracts import Contract, ContractId
from .d98 import D98Source
from .evidence import Evidence
from .guard import Guard
from .rules import InputError, Market, Span
from .selection import selected_weeks, weekly_lists
from .store import Store


def population(
    store: Store, evidence: Evidence, snapshot: list[dict[str, Any]] | None = None
) -> dict[ContractId, Contract]:
    """Contracts proven by the stored bundle and the evidence table made for that bundle."""
    saved = store.document("bundle")
    if saved is None:
        raise InputError("take the metadata bundle first")
    metadata.check_binding(saved, evidence)
    store.bind("evidence", evidence.sha256)
    if store.market.name == "coin":
        return metadata.coin_contracts(saved)
    if snapshot is None:
        raise ValueError("stock population needs the preserved 2026-11-10 list")
    return metadata.stock_contracts(saved, snapshot, evidence)


def select(
    store: Store,
    contracts: dict[ContractId, Contract],
    evidence: Evidence,
    d98: D98Source | None = None,
) -> dict[str, Any]:
    if store.market.name == "coin":
        if d98 is None:
            raise ValueError("coin turnover comes from the verified D98 dataset")
        store.bind("d98_file", d98.sha256)
        hourly: Callable[[ContractId, int, int], dict[int, str]] = d98.turnover
    else:

        def hourly(contract: ContractId, start: int, end: int) -> dict[int, str]:
            return {r[0]: r[6] for r in store.rows("trade60", contract, start, end)}

    result = {
        "market": store.market.name,
        "bundle_sha256": evidence.bundle_sha256,
        "evidence_sha256": evidence.sha256,
        "weeks": weekly_lists(store.market, contracts.values(), hourly, evidence),
    }
    store.save_document("selection", result)
    return result


def selection(store: Store) -> dict[ContractId, list[tuple[int, int]]]:
    saved = store.document("selection")
    if saved is None:
        raise InputError("build the weekly lists first")
    return selected_weeks(saved["weeks"])


def collect_hourly(
    collector: Collector, guard: Guard, contracts: dict[ContractId, Contract]
) -> None:
    """Every US stock candidate, because each of them competes for a weekly slot."""
    guard.allow_metadata(c.symbol for c in contracts)
    guard.allow_prices(contracts.values())
    for contract in contracts.values():
        collector.bars("trade60", contract, hourly_spans(collector.store.market, contract))


def collect_selected(
    collector: Collector,
    guard: Guard,
    contracts: dict[ContractId, Contract],
    evidence: Evidence,
    d98: D98Source | None = None,
) -> None:
    store = collector.store
    market = store.market
    weeks = selection(store)
    if not weeks:
        return
    chosen = {c: contracts[c] for c in weeks}
    if market.name == "stock":
        guard.allow_metadata(c.symbol for c in chosen)
    guard.allow_prices(chosen.values())
    plans = {c: signal_spans(market, chosen[c], weeks[c], evidence) for c in weeks}
    if not all(plans.values()):
        raise InputError("a selected contract has no whole five-minute bar")
    oldest = min(plans, key=lambda c: (plans[c][0][0], c))
    collector.probe(chosen[oldest], plans[oldest], evidence)
    for contract_id, spans in plans.items():
        contract = chosen[contract_id]
        collector.bars("trade5", contract, spans)
        if market.name == "stock":
            collector.funding(contract, funding_spans(market, contract, weeks[contract_id]))
        settlements = settlement_times(market, store, d98)
        due = [
            t
            for span in trade_spans(market, contract, weeks[contract_id])
            for t in settlements(contract_id, span)
        ]
        collector.marks(contract, due)


def settlement_times(
    market: Market, store: Store, d98: D98Source | None
) -> Callable[[ContractId, Span], list[int]]:
    """Settlements inside one span; the caller never asks for a span across the seal."""
    if market.name == "coin":
        if d98 is None:
            raise ValueError("coin settlements come from the verified D98 dataset")
        return lambda contract, span: d98.settlements(contract, *span)
    return lambda contract, span: store.times("funding", contract, *span)


def audit(
    store: Store,
    contracts: dict[ContractId, Contract],
    evidence: Evidence,
    d98: D98Source | None = None,
    snapshot: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    saved = store.document("bundle")
    copies: dict[ContractId, dict[str, Any]] = {}
    if store.market.name == "coin":
        specs = {
            ContractId(r["symbol"], r["launch"]): (r["instrument"], r["tiers"])
            for r in saved["contracts"]
        }
    else:
        if snapshot is None:
            raise ValueError("closed stock items need the preserved 2026-11-10 list")
        rows, copies = (
            {ContractId(r["symbol"], int(r["launchTime"])): r for r in listed}
            for listed in ((*saved["trading"], *saved["closed"]), snapshot)
        )
        tiers = {ContractId(r["symbol"], r["launch"]): r for r in saved["tiers"]}
        # The risk table is keyed by symbol only, so an earlier round cannot be asked for.
        named = {c.symbol for c in rows}
        for contract in contracts:
            if contract not in rows and contract.symbol in named:
                tiers[contract] = {"rows": [], "refused": "symbol names a later round"}
        specs = {c: (rows.get(c), tiers.get(c)) for c in contracts}
    report = audit_inputs(
        store.market,
        store,
        contracts,
        selection(store),
        evidence,
        settlement_times(store.market, store, d98),
        specs,
        copies,
        None if d98 is None else d98.candles,
    )
    body = report["body"] | {
        "F": saved["F"],
        "bundle_span_ms": [
            saved["F"] - saved["first_request"],
            saved["second_pass_end"] - saved["F"],
        ],
        "bundle_sha256": evidence.bundle_sha256,
        "evidence_sha256": evidence.sha256,
        "d98_file_sha256": store.identity("d98_file"),
    }
    return {"body": body, "sha256": digest(body)}
