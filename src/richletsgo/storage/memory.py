"""Serializable, account-scoped in-memory transactions for offline tests."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from types import TracebackType
from typing import Self

from richletsgo.domain import Environment, Qty, StrategyId, Symbol
from richletsgo.oms.models import OrderRecord
from richletsgo.portfolio.models import Action, CloseIntent, ProtectionRecovery, StrategyBook
from richletsgo.risk.records import DecisionRecord, EpisodeRecord, EpisodeState

from .contracts import (
    DecisionRepository,
    EpisodeRepository,
    FillRecord,
    FillRepository,
    LoggedOrderEvent,
    OrderEventLog,
    OrderRepository,
    PortfolioRepository,
    PositionRepository,
    RecoveryRepository,
    UnitOfWork,
)
from .errors import DuplicateExecId, DuplicateSignalId, StorageError

IMMUTABLE_RECOVERY = frozenset(
    ("config_version", "boundary_input", "boundary_output", "position_snapshot", "funding_record")
)


@dataclass
class _State:
    orders: dict[str, OrderRecord] = field(default_factory=dict)
    fills: dict[str, FillRecord] = field(default_factory=dict)
    events: list[LoggedOrderEvent] = field(default_factory=list)
    positions: dict[tuple[StrategyId, Symbol], Qty] = field(default_factory=dict)
    decisions: dict[str, DecisionRecord] = field(default_factory=dict)
    episodes: dict[str, EpisodeRecord] = field(default_factory=dict)

    books: dict[tuple[StrategyId, Symbol], StrategyBook] = field(default_factory=dict)
    intents: dict[str, CloseIntent] = field(default_factory=dict)
    actions: dict[str, Action] = field(default_factory=dict)
    emitted: set[str] = field(default_factory=set)
    paused: set[Symbol] = field(default_factory=set)
    funding_ids: set[str] = field(default_factory=set)
    stop_revisions: dict[Symbol, int] = field(default_factory=dict)

    stop_times: dict[Symbol, datetime] = field(default_factory=dict)
    pause_revisions: dict[Symbol, int] = field(default_factory=dict)
    recoveries: dict[tuple[StrategyId, Symbol], ProtectionRecovery] = field(default_factory=dict)

    fill_times: dict[Symbol, datetime] = field(default_factory=dict)

    recovery_data: dict[str, str] = field(default_factory=dict)

    recovery_archive: dict[str, str] = field(default_factory=dict)
    recovery_index: dict[str, dict[str, None]] = field(default_factory=dict)

    def clone(self) -> "_State":
        # Values are immutable, including nested raw event payloads.
        return _State(
            self.orders.copy(),
            self.fills.copy(),
            self.events.copy(),
            self.positions.copy(),
            self.decisions.copy(),
            self.episodes.copy(),
            self.books.copy(),
            self.intents.copy(),
            self.actions.copy(),
            self.emitted.copy(),
            self.paused.copy(),
            self.funding_ids.copy(),
            self.stop_revisions.copy(),
            self.stop_times.copy(),
            self.pause_revisions.copy(),
            self.recoveries.copy(),
            self.fill_times.copy(),
            self.recovery_data.copy(),
            self.recovery_archive,  # copy on first archival write, not on every tick
            self.recovery_index.copy(),
        )


class InMemoryDatabase:
    """One database per account; transactions hold its lock until commit/rollback."""

    def __init__(
        self,
        account_id: str,
        environment: Environment,
        *,
        now: Callable[[], datetime] | None = None,
        working_set_days: int = 7,
    ) -> None:
        if not account_id or not isinstance(environment, Environment):
            raise ValueError("account and environment are required")
        self.account_id = account_id
        self.environment = environment
        if working_set_days < 7:
            raise ValueError("working set must cover at least seven days")
        self.now = now
        self.working_set_days = working_set_days
        self._state = _State()
        self._lock = asyncio.Lock()

    def unit_of_work(self, recovery_keys: tuple[str, ...] = ()) -> UnitOfWork:
        return InMemoryUnitOfWork(self)


class _Orders:
    def __init__(self, owner: "InMemoryUnitOfWork") -> None:
        self.owner = owner

    def get(self, key: str) -> OrderRecord | None:
        return self.owner.state.orders.get(key)

    def find(self, order_link_id: str | None, exchange_order_id: str | None) -> OrderRecord | None:
        matches = [
            r
            for r in self.all()
            if (order_link_id is not None and r.order_link_id == order_link_id)
            or (exchange_order_id is not None and r.exchange_order_id == exchange_order_id)
        ]
        if len(matches) > 1:
            raise ValueError("conflicting order identities")
        if not matches:
            return None
        result = matches[0]
        if order_link_id and result.order_link_id and order_link_id != result.order_link_id:
            raise ValueError("conflicting order link ID")
        if (
            exchange_order_id
            and result.exchange_order_id
            and exchange_order_id != result.exchange_order_id
        ):
            raise ValueError("conflicting exchange order ID")
        return result

    def put(self, order: OrderRecord) -> None:
        previous = self.find(order.order_link_id, order.exchange_order_id)
        if previous is not None and previous.key != order.key:
            raise ValueError("cannot change the persistent identity of an order")
        self.owner.state.orders[order.key] = order

    def all(self) -> tuple[OrderRecord, ...]:
        return tuple(self.owner.state.orders.values())


class _Fills:
    def __init__(self, owner: "InMemoryUnitOfWork") -> None:
        self.owner = owner

    def get(self, exec_id: str) -> FillRecord | None:
        return self.owner.state.fills.get(exec_id)

    def add(self, fill: FillRecord) -> None:
        if self.get(fill.event.exec_id) is not None:
            raise DuplicateExecId("duplicate exec_id")
        self.owner.state.fills[fill.event.exec_id] = fill

    def replace(self, fill: FillRecord) -> None:
        if self.get(fill.event.exec_id) is None:
            raise KeyError(fill.event.exec_id)
        self.owner.state.fills[fill.event.exec_id] = fill

    def all(self) -> tuple[FillRecord, ...]:
        return tuple(self.owner.state.fills.values())


class _Events:
    def __init__(self, owner: "InMemoryUnitOfWork") -> None:
        self.owner = owner

    def append(self, event: LoggedOrderEvent) -> None:
        self.owner.state.events.append(event)

    def all(self) -> tuple[LoggedOrderEvent, ...]:
        return tuple(self.owner.state.events)


class _Positions:
    def __init__(self, owner: "InMemoryUnitOfWork") -> None:
        self.owner = owner

    def get(self, strategy: StrategyId, symbol: Symbol) -> Qty:
        return self.owner.state.positions.get((strategy, symbol), Qty(Decimal(0)))

    def set(self, strategy: StrategyId, symbol: Symbol, qty: Qty) -> None:
        if (
            not isinstance(strategy, StrategyId)
            or not isinstance(symbol, Symbol)
            or not isinstance(qty, Qty)
        ):
            raise TypeError("position requires domain values")
        self.owner.state.positions[strategy, symbol] = qty

    def all(self) -> tuple[tuple[StrategyId, Symbol, Qty], ...]:
        return tuple(
            (strategy, symbol, qty)
            for (strategy, symbol), qty in self.owner.state.positions.items()
        )


class _Decisions:
    def __init__(self, owner: "InMemoryUnitOfWork") -> None:
        self.owner = owner

    def get(self, signal_id: str) -> DecisionRecord | None:
        return self.owner.state.decisions.get(signal_id)

    def add(self, decision: DecisionRecord) -> None:
        if decision.account_id != self.owner.database.account_id:
            raise ValueError("decision belongs to another account")
        if decision.signal_id in self.owner.state.decisions:
            raise DuplicateSignalId("duplicate signal_id decision")
        self.owner.state.decisions[decision.signal_id] = decision

    def all(self) -> tuple[DecisionRecord, ...]:
        return tuple(self.owner.state.decisions.values())


class _Episodes:
    def __init__(self, owner: "InMemoryUnitOfWork") -> None:
        self.owner = owner

    def get(self, episode_id: str) -> EpisodeRecord | None:
        return self.owner.state.episodes.get(episode_id)

    def active_for(self, strategy: StrategyId, symbol: Symbol) -> EpisodeRecord | None:
        active = [
            e
            for e in self.owner.state.episodes.values()
            if e.strategy is strategy and e.symbol is symbol and e.state is not EpisodeState.CLOSED
        ]
        if len(active) > 1:
            raise ValueError("multiple active episodes")
        return active[0] if active else None

    def put(self, episode: EpisodeRecord) -> None:
        if episode.state is not EpisodeState.CLOSED:
            current = self.active_for(episode.strategy, episode.symbol)
            if current is not None and current.episode_id != episode.episode_id:
                raise ValueError("another episode is already active for this strategy and symbol")
        self.owner.state.episodes[episode.episode_id] = episode

    def all(self) -> tuple[EpisodeRecord, ...]:
        return tuple(self.owner.state.episodes.values())


class _Portfolio:
    def __init__(self, owner: "InMemoryUnitOfWork") -> None:
        self.owner = owner

    def book(self, strategy: StrategyId, symbol: Symbol) -> StrategyBook:
        return self.owner.state.books.get((strategy, symbol), StrategyBook(strategy, symbol))

    def put_book(self, book: StrategyBook) -> None:
        self.owner.state.books[book.strategy, book.symbol] = book
        self.owner.positions.set(book.strategy, book.symbol, Qty(book.qty))

    def books(self) -> tuple[StrategyBook, ...]:
        return tuple(self.owner.state.books.values())

    def intent(self, episode_id: str) -> CloseIntent | None:
        return self.owner.state.intents.get(episode_id)

    def put_intent(self, intent: CloseIntent) -> None:
        self.owner.state.intents[intent.episode_id] = intent

    def intents(self) -> tuple[CloseIntent, ...]:
        return tuple(self.owner.state.intents.values())

    def has_action(self, key: str) -> bool:
        return key in self.owner.state.emitted

    def emit(self, action: Action) -> None:
        if action.key not in self.owner.state.emitted:
            self.owner.state.actions[action.key] = action
            self.owner.state.emitted.add(action.key)

    def actions(self) -> tuple[Action, ...]:
        return tuple(self.owner.state.actions.values())

    def acknowledge(self, key: str) -> None:
        self.owner.state.actions.pop(key, None)

    def paused(self, symbol: Symbol) -> bool:
        return symbol in self.owner.state.paused

    def pause(self, symbol: Symbol) -> None:
        self.owner.state.paused.add(symbol)
        self.owner.state.pause_revisions[symbol] = self.stop_revision(symbol)

    def funding_seen(self, funding_id: str) -> bool:
        return funding_id in self.owner.state.funding_ids

    def mark_funding(self, funding_id: str) -> None:
        self.owner.state.funding_ids.add(funding_id)

    def stop_revision(self, symbol: Symbol) -> int:
        return self.owner.state.stop_revisions.get(symbol, 0)

    def next_stop_revision(self, symbol: Symbol, at: datetime) -> None:
        self.owner.state.stop_revisions[symbol] = self.stop_revision(symbol) + 1
        self.owner.state.stop_times[symbol] = at

    def stop_snapshot_at(self, symbol: Symbol) -> datetime | None:
        return self.owner.state.stop_times.get(symbol)

    def last_fill_at(self, symbol: Symbol) -> datetime | None:
        return self.owner.state.fill_times.get(symbol)

    def record_fill_at(self, symbol: Symbol, at: datetime) -> None:
        self.owner.state.fill_times[symbol] = at

    def pause_revision(self, symbol: Symbol) -> int:
        return self.owner.state.pause_revisions.get(symbol, 0)

    def clear_pause(self, symbol: Symbol) -> None:
        self.owner.state.paused.discard(symbol)

    def recovery(self, strategy: StrategyId, symbol: Symbol) -> ProtectionRecovery | None:
        return self.owner.state.recoveries.get((strategy, symbol))

    def put_recovery(
        self, strategy: StrategyId, symbol: Symbol, recovery: ProtectionRecovery | None
    ) -> None:
        if recovery is None:
            self.owner.state.recoveries.pop((strategy, symbol), None)
        else:
            self.owner.state.recoveries[strategy, symbol] = recovery


class _Recovery:
    def __init__(self, owner: "InMemoryUnitOfWork") -> None:
        self.owner = owner

    def get(self, key: str) -> str | None:
        state = self.owner.state
        return state.recovery_data.get(key, state.recovery_archive.get(key))

    def put(self, key: str, value: str) -> None:
        state = self.owner.state
        if key.partition(":")[0] in IMMUTABLE_RECOVERY:
            previous = self.get(key)
            if previous is not None and previous != value:
                raise StorageError("immutable recovery record conflict: " + key.partition(":")[0])
        # Identical replay cannot resurrect completed work.
        if key in state.recovery_archive and state.recovery_archive[key] == value:
            return
        if key in state.recovery_archive:
            self._writable_archive().pop(key)
        state.recovery_data[key] = value
        self._writable_index(key)[key] = None

    def items(self) -> tuple[tuple[str, str], ...]:
        state = self.owner.state
        return tuple(state.recovery_archive.items()) + tuple(state.recovery_data.items())

    def active(self, prefix: str) -> tuple[tuple[str, str], ...]:
        state = self.owner.state
        return tuple((k, state.recovery_data[k]) for k in state.recovery_index.get(prefix, {}))

    def archive(self, key: str) -> None:
        state = self.owner.state
        if key in state.recovery_data:
            self._writable_archive()[key] = state.recovery_data.pop(key)
            self._writable_index(key).pop(key, None)

    def _writable_archive(self) -> dict[str, str]:
        state = self.owner.state
        if state.recovery_archive is self.owner.database._state.recovery_archive:
            state.recovery_archive = state.recovery_archive.copy()
        return state.recovery_archive

    def _writable_index(self, key: str) -> dict[str, None]:
        state = self.owner.state
        prefix = key.partition(":")[0] + ":"
        bucket = state.recovery_index.get(prefix)
        if bucket is None:
            bucket = {}
            state.recovery_index[prefix] = bucket
        elif bucket is self.owner.database._state.recovery_index.get(prefix):
            bucket = bucket.copy()
            state.recovery_index[prefix] = bucket
        return bucket


class InMemoryUnitOfWork:
    """Explicit commit. Exit without commit, exceptions and cancellation discard all staged state."""

    def __init__(self, database: InMemoryDatabase) -> None:
        self.database = database
        self.environment = database.environment
        self.recovery: RecoveryRepository = _Recovery(self)
        self._working: _State | None = None
        self.portfolio: PortfolioRepository = _Portfolio(self)
        self.orders: OrderRepository = _Orders(self)
        self.fills: FillRepository = _Fills(self)
        self.order_events: OrderEventLog = _Events(self)
        self.positions: PositionRepository = _Positions(self)
        self.decisions: DecisionRepository = _Decisions(self)
        self.episodes: EpisodeRepository = _Episodes(self)
        self._entered = False
        self._baseline: _State | None = None

    @property
    def entry_paused(self) -> bool:
        return False

    @property
    def state(self) -> _State:
        if self._working is None:
            raise RuntimeError("repository access requires an active, uncommitted transaction")
        return self._working

    async def __aenter__(self) -> Self:
        if self._entered:
            raise RuntimeError("nested/reentrant unit of work is not supported")
        self._entered = True
        try:
            await self.database._lock.acquire()
        except BaseException:
            self._entered = False
            raise
        self._working = self.database._state.clone()
        if self.database.now is not None:
            from .working_set import working_set

            self._working = working_set(
                self._working,
                self.database.now() - timedelta(days=self.database.working_set_days),
            )
        self._baseline = self.state.clone()
        return self

    async def commit(self) -> None:
        # No await between publication and clearing staged state.
        if self.database.now is None:
            self.database._state = self.state.clone()
            self._working = None
            return
        from dataclasses import fields

        assert self._baseline is not None
        merged = self.database._state.clone()
        for descriptor in fields(_State):
            before, after = (
                getattr(self._baseline, descriptor.name),
                getattr(self.state, descriptor.name),
            )
            if isinstance(after, dict):
                target = getattr(merged, descriptor.name).copy()
                for key in before.keys() - after.keys():
                    target.pop(key, None)
                for key, value in after.items():
                    if key not in before or value != before[key]:
                        if (
                            key not in before
                            and key in target
                            and descriptor.name in ("fills", "decisions")
                        ):
                            raise (
                                DuplicateExecId if descriptor.name == "fills" else DuplicateSignalId
                            )("duplicate persistent identity")
                        target[key] = value
                setattr(merged, descriptor.name, target)
            else:
                setattr(merged, descriptor.name, after.copy())
        self.database._state = merged
        self._working = None

    async def archived_outbox_keys(self, keys: tuple[str, ...]) -> frozenset[str]:
        return frozenset(key for key in keys if key in self.state.recovery_archive)

    async def commit_if_changed(self) -> None:
        # Memory has no durable transaction markers or fsync.
        await self.commit()

    async def rollback(self) -> None:
        self._working = None

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        try:
            await self.rollback()
        finally:
            self._entered = False
            self.database._lock.release()
