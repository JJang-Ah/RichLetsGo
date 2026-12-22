"""Resumable D76 boundaries and nonblocking protective/control maintenance."""

import asyncio
import copy
import hashlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol

from richletsgo.control.service import CommandService
from richletsgo.domain import Clock, StrategyId, Symbol
from richletsgo.marketdata.models import Bar, Interval
from richletsgo.notify.events import Notice
from richletsgo.oms.synchronizer import Synchronizer
from richletsgo.portfolio.funding import (
    FundingSnapshotMissing,
    FundingTimeInvalid,
    allocate,
    position_snapshot,
    validate_settlement,
)
from richletsgo.portfolio.service import PortfolioService
from richletsgo.portfolio.signals import MarketSignal
from richletsgo.risk.checks import StrategyRiskInput, evaluate_pauses
from richletsgo.risk.equity import AccountSnapshot, CashFlow, EquityTracker
from richletsgo.risk.gate import Admission, MarketInputs, RiskGate
from richletsgo.risk.guards import DATA_PAUSE_REASON
from richletsgo.risk.pause import Pause, PauseKind
from richletsgo.storage.codec import decode, encode
from richletsgo.storage.contracts import UnitOfWork
from richletsgo.storage.errors import CommitOutcomeUnknown
from richletsgo.strategy.boundary import boundary_steps


@dataclass(frozen=True)
class FundingPayment:
    funding_id: str
    symbol: Symbol
    settled_at: datetime
    cost: Decimal


@dataclass(frozen=True)
class LoopPolicy:
    tick: timedelta
    bar_wait: timedelta
    max_signal_age: timedelta
    rest_every: timedelta = timedelta(minutes=1)
    products_every: timedelta = timedelta(days=1)
    warning_window: timedelta = timedelta(minutes=1)

    def __post_init__(self) -> None:
        if any(
            v <= timedelta(0)
            for v in (
                self.tick,
                self.bar_wait,
                self.max_signal_age,
                self.rest_every,
                self.products_every,
                self.warning_window,
            )
        ):
            raise ValueError("positive Trader loop durations required")


class LiveInputs(Protocol):
    async def route(
        self,
        signal: MarketSignal,
        market: MarketInputs,
        figures: dict[StrategyId, StrategyRiskInput],
    ) -> Admission: ...
    async def check_liquidation(self) -> None: ...
    async def warmup(self, earliest: datetime) -> tuple[Bar, ...]: ...
    async def bar(self, symbol: Symbol, interval: Interval, at: datetime) -> Bar | None: ...
    async def funding(self, since: datetime) -> tuple[FundingPayment, ...]: ...
    async def account(self) -> AccountSnapshot: ...
    async def cash_flows(self, since: datetime) -> tuple[CashFlow, ...]: ...
    async def maintain(self) -> None: ...
    async def market(self, symbol: Symbol) -> MarketInputs: ...
    async def figures(
        self, uow: UnitOfWork, baseline: dict[str, str]
    ) -> dict[StrategyId, StrategyRiskInput]: ...
    async def signals(
        self, uow: UnitOfWork, at: datetime, bars: tuple[Bar, ...], available: frozenset[Symbol]
    ) -> tuple[MarketSignal, ...]: ...


class BoundaryWaiting(Exception):
    """A boundary may wait; periodic protection and operator control must keep running."""


class Trader:
    def __init__(
        self,
        *,
        uow: Callable[[], UnitOfWork],
        clock: Clock,
        gate: RiskGate,
        portfolio: PortfolioService,
        synchronizer: Synchronizer,
        control: CommandService,
        inputs: LiveInputs,
        policy: LoopPolicy,
        symbols: tuple[Symbol, ...],
        resolve_commit: Callable[[str], Awaitable[bool]],
        recover: Callable[[], Awaitable[None]],
        config_record: str,
        alert: Callable[[str], None],
        initialize_tracker: bool = False,
    ) -> None:
        if not symbols or len(set(symbols)) != len(symbols):
            raise ValueError("unique Trader symbols required")
        self.uow, self.clock, self.gate, self.portfolio, self.sync = (
            uow,
            clock,
            gate,
            portfolio,
            synchronizer,
        )
        self.control, self.inputs, self.policy, self.symbols = control, inputs, policy, symbols
        self.gate.audit_runtime = True
        self.resolve_commit, self.recover, self.alert = resolve_commit, recover, alert
        self.ready = False
        self._boot_complete = False
        self.funding_wait = False
        self.stopping = False
        self.sync.sender.entry_ready = lambda: self.gate.entry_ready()
        self.sync.sender.entry_allowed = lambda order: (
            self.gate.entry_ready() and not self.gate.pauses.blocking(order.strategy, order.symbol)
        )
        self.gate.entry_ready = self.can_enter
        self._bars: dict[tuple[datetime, Symbol, Interval], Bar] = {}
        self._boundaries: set[datetime] = set()
        self._pending_txn: str | None = None
        self._pending_publish: tuple[Any, ...] | None = None
        self._last_tick: datetime | None = None
        self._last_rest: datetime | None = None
        self._last_products: datetime | None = None
        self.last_boundary: datetime | None = None
        self.last_commit: datetime | None = None
        self._lifecycle = asyncio.Lock()
        self._maintenance_lock = asyncio.Lock()
        self._boundary_lock = asyncio.Lock()
        self.config_record = config_record
        self.initialize_tracker = initialize_tracker

    def can_enter(self) -> bool:
        return (
            self.ready
            and self.gate.tracker.equity_confirmed
            and self._boot_complete
            and not self.funding_wait
            and not self.stopping
            and self.sync.gateway.connected
            and self.gate.tracker.day_start == Interval.DAY.floor(self.clock.now())
            and self.gate.tracker.equity > 0
        )

    async def _commit(self, uow: UnitOfWork) -> None:
        try:
            await uow.commit()
        except CommitOutcomeUnknown as error:
            self._pending_txn = error.txn_id
            self.ready = False
            raise
        except OSError:
            self._pending_publish = None
            raise
        self.last_commit = self.clock.now()

    def retain_created(self, u: UnitOfWork) -> None:
        for at in self._boundaries:
            if self.clock.now() - at > self.policy.max_signal_age:
                continue
            output = u.recovery.get("boundary_output:" + at.isoformat())
            if output is None:
                continue
            for signal in decode(output):
                decision = u.decisions.get(signal.signal_id)
                order = (
                    u.orders.get(decision.order_key) if decision and decision.order_key else None
                )
                if (
                    order is not None
                    and order.state.value == "CREATED"
                    and (order.expires_at is None or order.expires_at > self.clock.now())
                ):
                    self.sync.preserve_created_entries.add(order.key)
                    self.sync.sender.proven_entries.add(order.key)

    async def boot(self) -> bool:
        async with self._lifecycle:
            self.ready = False
            self._boot_complete = False
            try:
                await self.control.startup()
                async with self.uow() as u:
                    # Config is public and hashed by the loader; credentials never enter this record.
                    u.recovery.put(
                        "config_version:" + hashlib.sha256(self.config_record.encode()).hexdigest(),
                        self.config_record,
                    )
                    old = u.recovery.get("trader:last_boundary")
                    self.last_boundary = datetime.fromisoformat(old) if old else None
                    for _, raw in u.recovery.active("boundary_input:"):
                        item = decode(raw)
                        if isinstance(item, dict) and "at" in item:
                            at = item["at"]
                            if self.last_boundary is None or at > self.last_boundary:
                                self._boundaries.add(at)
                    self.retain_created(u)
                    await self._commit(u)
                if not await self.sync.synchronize():
                    return (
                        False  # Includes stabilization limit and out-of-range watermark failures.
                    )
                first = (
                    self.last_boundary + Interval.HOUR.duration
                    if self.last_boundary
                    else Interval.HOUR.floor(self.clock.now())
                )
                earliest = min(self._boundaries | {first, Interval.HOUR.floor(self.clock.now())})
                for bar in await self.inputs.warmup(earliest):
                    self._bars[bar.end, bar.symbol, bar.interval] = bar
                # Expired entries and protective actions run before opening the memory gate.
                await self.sync.tick()
                await self.control.tick()
                cursor = (
                    self.last_boundary + Interval.HOUR.duration
                    if self.last_boundary
                    else Interval.HOUR.floor(self.clock.now())
                )
                while cursor <= Interval.HOUR.floor(self.clock.now()):
                    self._boundaries.add(cursor)
                    cursor += Interval.HOUR.duration
                self._boot_complete = True
                self.ready = True
                return True
            except (OSError, ValueError):
                self.alert(Notice("Trader boot incomplete", code="trader_boot"))
                return False

    async def accept(self, bar: Bar) -> None:
        if bar.symbol not in self.symbols or bar.interval not in (Interval.HOUR, Interval.DAY):
            raise ValueError("unexpected Trader candle")
        if self.last_boundary is not None and bar.end <= self.last_boundary:
            return
        key = (bar.end, bar.symbol, bar.interval)
        previous = self._bars.get(key)
        if previous is not None and not previous.same_values(bar):
            self.ready = False
            raise ValueError("conflicting confirmed candle")
        self._bars[key] = bar
        self._boundaries.add(bar.end)

    async def _recover_storage(self, now: datetime) -> None:
        """Caller owns boundary lock; marker waits never own the account lock."""
        if self.sync.sender.pending_entries:
            self.ready = False
            for txn, order in tuple(self.sync.sender.pending_entries.items()):
                if await self.resolve_commit(txn):
                    self.sync.sender.proven_entries.add(order.key)
                else:
                    self.sync.sender.pending_entries.pop(txn, None)
                    await self.sync.discard_unsent(order.key)
            await self.recover()
            self.ready = self._boot_complete and not self.stopping
        if self._pending_txn is not None:
            self.ready = False
            committed = await self.resolve_commit(self._pending_txn)
            if committed:
                async with self.uow() as u:
                    self.retain_created(u)
            await (
                self.recover()
            )  # Journal and exchange reconciliation before any entry continuation.
            if committed and self._pending_publish:
                tracker, pauses, old_pauses, previous = self._pending_publish
                async with self.gate.account_lock:

                    def operator_risk(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
                        return [
                            p for p in items if p["kind"] != PauseKind.ENTRY_PAUSED_SYSTEM.value
                        ]

                    if (
                        operator_risk(self.gate.pauses.to_json()) == operator_risk(old_pauses)
                        and self.gate.tracker.state == previous
                    ):
                        # Reconciliation may add/remove sync/storage pauses. Keep its
                        # current system set rather than resurrecting a cleared pause.
                        pauses.clear(PauseKind.ENTRY_PAUSED_SYSTEM)
                        for pause in self.gate.pauses.active():
                            if pause.kind is PauseKind.ENTRY_PAUSED_SYSTEM:
                                pauses.add(pause)
                        self.gate.tracker.publish(tracker)
                        self.gate.pauses.publish(pauses)
                    else:
                        self.gate.pauses.add(
                            Pause(PauseKind.ENTRY_PAUSED_SYSTEM, "boundary_state_reconcile", now)
                        )
            self._pending_publish = None
            self._pending_txn = None
            self.ready = self._boot_complete and not self.stopping
        if self.uow().entry_paused:
            self.ready = False
            await self.recover()
            self.ready = self._boot_complete and not self.stopping

    async def maintenance(self) -> None:
        async with self._maintenance_lock:
            await self._maintenance()

    async def _maintenance(self) -> None:
        now = self.clock.now()
        if self._last_tick is not None and now - self._last_tick < self.policy.tick:
            return
        self._last_tick = now
        # Date rollover is already fail-closed in can_enter(). Only the boundary
        # funding stage owns funding_wait; maintenance must not re-arm it between
        # settlement completion and the new account tracker publication.
        expected = (
            self.last_boundary + Interval.HOUR.duration
            if self.last_boundary
            else Interval.HOUR.floor(now)
        )
        if expected <= Interval.HOUR.floor(now):
            self._boundaries.add(expected)
        if (
            self.sync.sender.pending_entries
            or self._pending_txn is not None
            or self.uow().entry_paused
        ):
            async with self._boundary_lock:
                await self._recover_storage(now)
        await self.sync.tick()
        await self.inputs.check_liquidation()
        await self.control.tick()  # Actual terminal order observations, not outbox acknowledgement.
        if self._last_rest is None or now - self._last_rest >= self.policy.rest_every:
            # A routine comparison must not turn a concurrent boundary signal
            # into an immutable "Trader not ready" decision. Serialize its sync
            # pauses and account observation with the entire boundary instead.
            async with self._boundary_lock:
                stable = await self.sync.synchronize()
                self.ready = stable and self._boot_complete and not self.stopping
                if stable and Interval.DAY.floor(now) == self.gate.tracker.day_start:
                    await self.inputs.market(self.symbols[0])
                    snapshot = await self.inputs.account()
                    since = self.gate.tracker.state.latest.at
                    if since <= snapshot.at and await self._history_available(since):
                        await self.observe(snapshot, await self.inputs.cash_flows(since))
                self._last_rest = now
        if self._last_products is None or now - self._last_products >= self.policy.products_every:
            await self.inputs.maintain()
            self._last_products = now
        for txn in tuple(self.sync.sender.pending_entries):
            order = self.sync.sender.pending_entries[txn]
            if not self.gate.pauses.blocking(order.strategy, order.symbol):
                await self.sync.sender.resume_entry_commit(txn, self.resolve_commit)

    async def step(self) -> None:
        await self.maintenance()
        await self.process_next()

    async def process_next(self) -> bool:
        """Process a queued boundary only after the last comparison has released it."""
        async with self._boundary_lock:
            if self.ready and not self.stopping and self._boundaries:
                return await self.process(min(self._boundaries))
            return False

    async def _history_available(self, required: datetime) -> bool:
        now = self.clock.now()
        if required > now:
            return False
        if required >= now - self.sync.policy.history_window:
            return True
        # A recent reconciliation watermark cannot prove that an older boundary or
        # account interval was covered. Use the existing manual gap-recovery path.
        self.sync.sender.pause("history_out_of_range")
        async with self.uow() as u:
            for symbol in self.symbols:
                u.recovery.put("history_gap:" + symbol.value, "unresolved")
            await self._commit(u)
        return False

    async def process(self, at: datetime) -> bool:
        if at > self.clock.now() or not await self._history_available(self.last_boundary or at):
            return False
        root = at.isoformat()
        key = "boundary_input:" + root
        async with self.uow() as u:
            saved = u.recovery.get(key)
        if saved:
            source = decode(saved)
        else:
            intervals = (
                (Interval.HOUR, Interval.DAY) if Interval.DAY.aligned(at) else (Interval.HOUR,)
            )
            bars, available = [], set(self.symbols)
            for symbol in self.symbols:
                for interval in intervals:
                    bar = self._bars.get((at, symbol, interval))
                    if bar is None and self.clock.now() < at + self.policy.bar_wait:
                        return False
                    if bar is None:
                        bar = await self.inputs.bar(symbol, interval, at)
                    if bar is None:
                        available.discard(symbol)
                        self.gate.pauses.add(
                            Pause(
                                PauseKind.ENTRY_PAUSED_SYSTEM,
                                DATA_PAUSE_REASON,
                                self.clock.now(),
                                symbol=symbol,
                            )
                        )
                    elif bar.end != at or bar.symbol is not symbol or bar.interval is not interval:
                        raise ValueError("REST boundary candle mismatch")
                    else:
                        bars.append(bar)
            source = {
                "at": at,
                "bars": tuple(bars),
                "available": tuple(sorted(available, key=lambda s: s.value)),
            }
            async with self.uow() as u:
                u.recovery.put(key, encode(source))
                await self._commit(u)

        async def done(u: UnitOfWork, stage: str) -> bool:
            return u.recovery.get("boundary_checkpoint:" + root + ":" + stage) is not None

        async def mark(u: UnitOfWork, stage: str) -> None:
            u.recovery.put("boundary_checkpoint:" + root + ":" + stage, "true")
            await self._commit(u)

        async def fills() -> None:
            # Authoritative lookup plus buffered execution ingestion precedes the freeze.
            await self.sync.tick()
            if not await self.sync.confirm_fills(
                self.clock.now() - self.sync.policy.history_window
            ):
                raise BoundaryWaiting
            async with self.uow() as u:
                if not await done(u, "fills"):
                    for symbol in self.symbols:
                        position_snapshot(u, at, symbol)
                    await mark(u, "fills")

        async def funding() -> None:
            payments = await self.inputs.funding(self.clock.now() - self.sync.policy.history_window)
            async with self.uow() as u:
                for payment in payments:
                    try:
                        validate_settlement(payment.settled_at)
                    except FundingTimeInvalid:
                        u.recovery.put(
                            "pending_funding:" + payment.funding_id,
                            json.dumps(
                                {
                                    "symbol": payment.symbol.value,
                                    "at": payment.settled_at.isoformat(),
                                    "cost": str(payment.cost),
                                    "reason": "off_hour",
                                }
                            ),
                        )
                        self.alert(
                            Notice(
                                "off-hour funding settlement: 수동 확인 필요 "
                                + payment.symbol.value,
                                code="funding_off_hour",
                                symbol=payment.symbol.value,
                            )
                        )
                        continue
                    if not u.portfolio.funding_seen(payment.funding_id):
                        try:
                            allocate(
                                u,
                                payment.funding_id,
                                payment.symbol,
                                payment.cost,
                                payment.settled_at,
                            )
                        except FundingSnapshotMissing:
                            u.recovery.put(
                                "pending_funding:" + payment.funding_id,
                                json.dumps(
                                    {
                                        "symbol": payment.symbol.value,
                                        "at": payment.settled_at.isoformat(),
                                        "cost": str(payment.cost),
                                    }
                                ),
                            )
                            continue
                    u.recovery.put(
                        "funding_received:"
                        + payment.settled_at.isoformat()
                        + ":"
                        + payment.symbol.value,
                        "true",
                    )
                    u.recovery.archive("pending_funding:" + payment.funding_id)
                waiting = False
                if Interval.DAY.aligned(at):
                    for symbol in self.symbols:
                        positions = position_snapshot(u, at, symbol)
                        if (
                            any(Decimal(q) for q in positions.values())
                            and u.recovery.get("funding_received:" + root + ":" + symbol.value)
                            is None
                        ):
                            waiting = True
                if waiting:
                    await self._commit(u)
                    self.funding_wait = True
                    self.alert(
                        Notice(
                            "midnight funding pending: entries paused for all symbols",
                            code="funding_pending",
                        )
                    )
                    raise BoundaryWaiting
                was_waiting = self.funding_wait
                self.funding_wait = False
                if was_waiting:
                    self.alert(
                        Notice("midnight funding confirmed", code="funding_pending", resolved=True)
                    )
                await mark(u, "funding")

        async def account() -> None:
            async with self.uow() as u:
                if await done(u, "account"):
                    return
                prepared = u.recovery.get("boundary_input:" + root + ":account")
                first_account = self.initialize_tracker and (
                    u.recovery.get("equity_tracker") is None
                    or not self.gate.tracker.equity_confirmed
                )
            if prepared:
                snapshot, flows = decode(prepared)
            else:
                await self.inputs.market(self.symbols[0])
                snapshot = await self.inputs.account()
                if snapshot.at < at:
                    raise BoundaryWaiting
                since = (
                    Interval.DAY.floor(snapshot.at)
                    if first_account
                    else self.gate.tracker.day_start
                )
                if not await self._history_available(since):
                    raise BoundaryWaiting
                flows = await self.inputs.cash_flows(since)
                if any(f.at > snapshot.at for f in flows):
                    raise BoundaryWaiting
                async with self.uow() as u:
                    u.recovery.put("boundary_input:" + root + ":account", encode((snapshot, flows)))
                    await self._commit(u)
            async with self.gate.account_lock:
                tracker, pauses = (
                    EquityTracker(self.gate.tracker.state),
                    copy.deepcopy(self.gate.pauses),
                )
                async with self.uow() as u:
                    initial = self.initialize_tracker and (
                        u.recovery.get("equity_tracker") is None
                        or not self.gate.tracker.equity_confirmed
                    )
                if initial:
                    # First account baseline is initialized only AFTER funding is known.
                    tracker = EquityTracker.open(snapshot)
                    tracker = EquityTracker(
                        replace(tracker.state, seen_flows=frozenset(f.flow_id for f in flows))
                    )
                elif Interval.DAY.aligned(at) and at > tracker.day_start:
                    previous_day = tracker.day_start
                    new_deposits = sum(
                        (f.amount for f in flows if f.flow_id not in tracker.state.seen_flows),
                        Decimal(0),
                    )
                    summary: dict[str, Any] = {
                        "boundary": at.isoformat(),
                        "day": previous_day.isoformat(),
                        "pnl_d81": str(
                            snapshot.equity
                            - tracker.state.net_deposit
                            - new_deposits
                            - tracker.state.baseline
                        ),
                        "ai_cost": "비활성",
                        "limit_usage": None,
                        "warnings": self.gate.pauses.to_json(),
                    }
                    tracker.start_day(snapshot, flows)
                    pauses.expire(snapshot.at)
                elif Interval.DAY.floor(snapshot.at) == tracker.day_start:
                    tracker.observe(snapshot, flows)
                async with self.uow() as u:
                    if (
                        not initial
                        and Interval.DAY.aligned(at)
                        and at > self.gate.tracker.day_start
                    ):
                        summary["fills"] = sum(
                            previous_day <= f.event.exec_time < at for f in u.fills.all()
                        )
                        summary["limit_usage"] = self.control.status_values(u).get("limit_usage")
                        u.recovery.put(
                            "daily_summary:" + previous_day.isoformat(),
                            json.dumps(summary, sort_keys=True),
                        )
                    if Interval.DAY.aligned(at) and at > self.gate.tracker.day_start:
                        u.recovery.put(
                            "daily_strategy_baseline",
                            json.dumps(
                                {
                                    s.value: str(
                                        sum(
                                            (
                                                b.net_realized
                                                for b in u.portfolio.books()
                                                if b.strategy is s
                                            ),
                                            Decimal(0),
                                        )
                                    )
                                    for s in StrategyId
                                }
                            ),
                        )
                    baseline = json.loads(u.recovery.get("daily_strategy_baseline") or "{}")
                    figures = await self.inputs.figures(u, baseline)
                    for pause in evaluate_pauses(
                        self.gate.limits, tracker, figures, self.clock.now()
                    ):
                        pauses.add(pause)
                    u.recovery.put("equity_tracker", encode(tracker.state))
                    u.recovery.put("pauses", json.dumps(pauses.to_json()))
                    self._pending_publish = (
                        tracker,
                        pauses,
                        self.gate.pauses.to_json(),
                        self.gate.tracker.state,
                    )
                    await mark(u, "account")
                self._pending_publish = None
                self.gate.tracker.publish(tracker)
                self.gate.pauses.publish(pauses)

        async def signals() -> None:
            async with self.uow() as u:
                output = u.recovery.get("boundary_output:" + root)
                if output is None:
                    generated = (
                        ()
                        if self.clock.now() - at > self.policy.max_signal_age
                        else await self.inputs.signals(
                            u, at, source["bars"], frozenset(source["available"])
                        )
                    )
                    u.recovery.put("boundary_output:" + root, encode(generated))
                    await self._commit(u)
                else:
                    generated = decode(output)
            for signal in generated:
                if self.clock.now() - at > self.policy.max_signal_age:
                    break
                market = await self.inputs.market(signal.symbol)
                snapshot = await self.inputs.account()
                if not await self._history_available(self.gate.tracker.day_start):
                    raise BoundaryWaiting
                flows = await self.inputs.cash_flows(self.gate.tracker.day_start)
                await self.observe(snapshot, flows)
                admission = await self.inputs.route(signal, market, await self._figures())
                if admission.order is not None and admission.order.state.value == "CREATED":
                    await self.sync.submit(admission.order)
            async with self.uow() as u:
                u.recovery.put("trader:last_boundary", root)
                await mark(u, "signals")
            self.last_boundary = at
            self._boundaries.discard(at)

        try:
            await boundary_steps(fills, funding, account, signals)
            return True
        except CommitOutcomeUnknown as error:
            self._pending_txn = error.txn_id
            self.ready = False
            raise
        except (BoundaryWaiting, FundingSnapshotMissing):
            return False

    async def observe(self, snapshot: AccountSnapshot, flows: tuple[CashFlow, ...]) -> None:
        """Publish observations and resulting risk pauses only after a known commit."""
        async with self.gate.account_lock:
            if snapshot.at < self.gate.tracker.state.latest.at:
                raise BoundaryWaiting
            tracker, pauses = (
                EquityTracker(self.gate.tracker.state),
                copy.deepcopy(self.gate.pauses),
            )
            tracker.observe(snapshot, flows)
            async with self.uow() as u:
                baseline = json.loads(u.recovery.get("daily_strategy_baseline") or "{}")
                figures = await self.inputs.figures(u, baseline)
                pauses.expire(self.clock.now())
                for pause in evaluate_pauses(self.gate.limits, tracker, figures, self.clock.now()):
                    pauses.add(pause)
                u.recovery.put("equity_tracker", encode(tracker.state))
                u.recovery.put("pauses", json.dumps(pauses.to_json()))
                self._pending_publish = (
                    tracker,
                    pauses,
                    self.gate.pauses.to_json(),
                    self.gate.tracker.state,
                )
                await self._commit(u)
            self._pending_publish = None
            self.gate.tracker.publish(tracker)
            self.gate.pauses.publish(pauses)

    async def _figures(self) -> dict[StrategyId, StrategyRiskInput]:
        async with self.uow() as u:
            baseline = json.loads(u.recovery.get("daily_strategy_baseline") or "{}")
            result = await self.inputs.figures(u, baseline)
            await self._commit(u)
            return result

    async def close(self) -> None:
        self.stopping = True
        self.ready = False
        async with self._boundary_lock:
            await self.sync.close()

    def health(self) -> dict[str, Any]:
        from richletsgo.notify.wording import WORDS

        active = self.gate.pauses.active()
        return {
            "synchronized": self.ready and self._boot_complete and not self.stopping,
            "pause_details": [
                {
                    "reason": p.reason if p.reason in WORDS else "",
                    "scoped": p.symbol is not None or p.strategy is not None,
                }
                for p in active
            ],
            "alive": not self.stopping,
            "ready": self.can_enter(),
            "last_boundary": self.last_boundary.isoformat() if self.last_boundary else None,
            "private_ws": self.sync.gateway.connected,
            "last_commit": self.last_commit.isoformat() if self.last_commit else None,
            "pauses": [p.kind.value for p in active],
        }
