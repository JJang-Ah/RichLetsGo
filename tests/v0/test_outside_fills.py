"""Orders of somebody else on our account: counted, never adopted, and never a dead end."""

import asyncio
import itertools
import random
from collections import deque
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D

import pytest
from test_oms import event as order_event
from test_oms import order
from test_portfolio import POLICY as CLOSE_POLICY
from test_recovery_integration import (
    POLICY,
    ProtectiveJournal,
    Synchronizer,
    bar,
    filled_account,
    setup,
    start,
)
from test_risk import BTC, NOW, counter

from richletsgo.domain import (
    Environment,
    ExecutionEvent,
    ManualClock,
    OrderPurpose,
    OrderState,
    Price,
    Qty,
    StrategyId,
)
from richletsgo.exchange.contracts import OrderRequest
from richletsgo.oms.fills import FillResult
from richletsgo.portfolio.models import ActionKind, StopParameters, StrategyBook
from richletsgo.portfolio.service import PortfolioService, invariants
from richletsgo.storage.contracts import FillStatus
from richletsgo.storage.memory import InMemoryDatabase
from richletsgo.storage.sqlite import SqliteDatabase

S1, S2 = StrategyId.S1, StrategyId.S2


class Account:
    """The real service on one of the two stores. Every `outside` is a confirmed foreign order."""

    def __init__(self, db):
        self.db, self.clock, self.ids = db, ManualClock(NOW), counter()
        self.second = 0
        self.start()

    def start(self):
        self.service = PortfolioService(self.db.unit_of_work, self.clock, self.ids, CLOSE_POLICY)

    async def hold(self, **held):
        async with self.db.unit_of_work() as u:
            for name, qty in held.items():
                stop = Price(D(90 if qty > 0 else 110))
                u.portfolio.put_book(
                    StrategyBook(StrategyId[name], BTC, D(qty), D(100), stop_price=stop)
                )
            await u.commit()

    async def outside(self, name, qty, *, times=1, fee="0.3", at=None):
        """Without `at`, each one is a second after the one before."""
        if at is None:
            self.second += 1
            at = self.second
        for _ in range(times):
            await self.fill(name, qty, at=at, fee=fee)
            await self.confirm(name, qty)

    async def fill(self, name, qty, *, at, fee="0.3", link=None):
        when = NOW + timedelta(seconds=at)
        return await self.service.on_execution(
            ExecutionEvent(
                "fill-" + name, link, name, BTC, Qty(D(qty)), Price(D(110)), D(fee), when, False
            )
        )

    async def confirm(self, name, qty):
        """What a successful order lookup does with the order of somebody else."""
        foreign = replace(
            order(purpose=OrderPurpose.CLOSE, qty=qty), order_link_id=None, exchange_order_id=name
        )
        await self.service.on_order(
            order_event(foreign, state=OrderState.FILLED, cumulative=str(abs(D(qty)))),
            reference_price=Price(D(110)),
            lookup_confirmed=True,
        )

    async def protect(self, qty):
        """S1 holds `qty` with a stop of that size that the exchange has confirmed."""
        await self.hold(S1=D(qty))
        stop = order(purpose=OrderPurpose.PROTECT, qty=str(-D(qty)), suffix="stop")
        async with self.db.unit_of_work() as u:
            u.orders.put(replace(stop, state=OrderState.OPEN, trigger_price=Price(D(90))))
            await u.commit()
        await self.service.tick()

    async def whole(self):
        """Everything that must not depend on the sequence of the answers."""
        async with self.db.unit_of_work() as u:
            books = [u.portfolio.book(s, BTC) for s in (S1, S2)]
            return (
                [(b.qty, b.avg_price, b.realized_pnl, b.fees, b.stops) for b in books],
                u.recovery.get("outside:BTCUSDT") or "0",
                sorted(a.key for a in u.portfolio.actions()),
                sorted((f.event.exec_id, f.status) for f in u.fills.all()),
                [k for k, _ in u.recovery.active("outside_order:")],
            )

    async def seen(self):
        async with self.db.unit_of_work() as u:
            return (
                u.portfolio.book(S1, BTC).qty,
                u.portfolio.book(S2, BTC).qty,
                D(u.recovery.get("outside:BTCUSDT") or 0),
            )

    async def open_keys(self):
        async with self.db.unit_of_work() as u:
            return [k for k, _ in u.recovery.active("outside:")]


@pytest.fixture(params=["memory", "sqlite"])
def account(request, tmp_path):
    if request.param == "memory":
        return Account(InMemoryDatabase("acct", Environment.DEMO))
    db = SqliteDatabase(tmp_path / "a.sqlite", "acct", Environment.DEMO, now=lambda: NOW)
    asyncio.run(db.migrate())
    return Account(db)


@pytest.mark.parametrize(
    "held, fills, expected",
    [
        ({}, ["-3"], (0, 0, -3)),  # the case that stopped the demo Trader
        ({}, ["-3", "3"], (0, 0, 0)),
        ({}, ["-3", "1", "-2", "4"], (0, 0, 0)),
        ({}, ["-3", "5"], (0, 0, 2)),  # closed and turned
        ({"S1": 1}, ["2"], (1, 0, 2)),  # added to ours
        ({"S1": 1}, ["2", "-2"], (1, 0, 0)),  # takes back its own first
        ({"S1": 1}, ["2", "-3"], (0, 0, 0)),
        ({"S1": 1}, ["-3"], (0, 0, -2)),  # turns the position
        ({"S1": 1}, ["-3", "2"], (0, 0, 0)),
        ({"S1": 1, "S2": 1}, ["-1.5"], (D("0.5"), 0, 0)),  # as before
        ({"S1": 1, "S2": 1}, ["-3"], (0, 0, -1)),
        ({"S1": -1}, ["3"], (0, 0, 2)),
    ],
)
def test_outside_quantity_is_counted_beside_the_books(account, held, fills, expected):
    async def scenario():
        await account.hold(**held)
        for i, qty in enumerate(fills):
            await account.outside(f"o{i}", qty, times=3)
            account.start()  # as after a restart
        assert await account.seen() == expected
        assert bool(await account.open_keys()) is bool(expected[2])
        async with account.db.unit_of_work() as u:
            assert {f.status for f in u.fills.all()} == {FillStatus.EXTERNAL}
            assert u.portfolio.paused(BTC)
            assert not u.orders.all()

    asyncio.run(scenario())


def test_any_order_of_fills_adds_up_to_the_exchange(account):
    chance = random.Random(7)
    if isinstance(account.db, SqliteDatabase):
        rounds = 1
    else:
        rounds = 30

    async def scenario():
        total = D(0)
        await account.hold(S1=D(1), S2=D(2))
        for i in range(8 * rounds):
            qty = D(chance.choice([-3, -2, -1, 1, 2, 3])) / 2
            total += qty
            await account.outside(f"o{i}", str(qty))
            assert sum(await account.seen()) == 3 + total
            one, two, _ = await account.seen()
            assert 0 <= one <= 1 and 0 <= two <= 2  # never opened, added to or turned

    asyncio.run(scenario())


def test_only_the_part_that_was_ours_is_charged(account):
    async def scenario():
        await account.hold(S1=D(1))
        await account.outside("o", "-3", fee="0.3")
        async with account.db.unit_of_work() as u:
            book = u.portfolio.book(S1, BTC)
            assert (book.qty, book.realized_pnl, book.fees) == (0, 10, D("0.1"))
            assert u.recovery.get("position_delta:fill-o") == '{"S1": "-1", "S2": "0"}'

    asyncio.run(scenario())


def test_a_fill_is_not_outside_before_the_exchange_was_asked(account):
    async def scenario():
        foreign = replace(
            order(purpose=OrderPurpose.CLOSE, qty="-3"), order_link_id=None, exchange_order_id="o"
        )
        fill = ExecutionEvent(
            "fill", None, "o", BTC, Qty(D(-3)), Price(D(110)), D(0), NOW, False
        )  # fmt: skip
        assert await account.service.on_execution(fill) is FillResult.PENDING_ATTRIBUTION
        await account.service.on_order(
            order_event(foreign, state=OrderState.FILLED, cumulative="3"),
            reference_price=Price(D(110)),
        )
        assert await account.seen() == (0, 0, 0)
        async with account.db.unit_of_work() as u:
            assert [f.status for f in u.fills.all()] == [FillStatus.PENDING_ATTRIBUTION]

    asyncio.run(scenario())


def test_our_own_order_may_still_not_exceed_the_books(account):
    async def scenario():
        mine = order(purpose=OrderPurpose.CLOSE, qty="-1")
        async with account.db.unit_of_work() as u:
            u.orders.put(mine)
            await u.commit()
        await account.outside("o", "3")
        fill = ExecutionEvent(
            "mine",
            mine.order_link_id,
            mine.exchange_order_id or "own",
            BTC,
            Qty(D(-1)),
            Price(D(110)),
            D(0),
            NOW,
            False,
        )
        with pytest.raises(ValueError, match="exceeds"):
            await account.service.on_execution(fill)
        assert await account.seen() == (0, 0, 3)

    asyncio.run(scenario())


# --- the sequence -------------------------------------------------------------------------------


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("sequence", [("in", "out"), ("out", "in")])
def test_the_answers_may_come_in_any_sequence(account, sequence, restart):
    """Codex's case: +1 is ours with its stop, somebody buys 2 and sells them a second later."""
    sizes = {"in": "2", "out": "-2"}

    async def scenario():
        await account.protect("1")
        for name in sequence:  # the fills are all here before any order is known
            await account.fill(name, sizes[name], at={"in": 1, "out": 2}[name])
        for name in sequence:
            if restart:
                account.start()
            await account.confirm(name, sizes[name])
            async with account.db.unit_of_work() as u:
                book = u.portfolio.book(S1, BTC)
                assert book.qty == 1 and [s.qty for s in book.stops] == [1]
                assert book.fees == book.realized_pnl == 0
                assert not any(a.kind is ActionKind.TRIM_STOP for a in u.portfolio.actions())
        assert await account.seen() == (1, 0, 0)
        assert (await account.whole())[4] == []

    asyncio.run(scenario())


def test_every_sequence_of_answers_ends_like_the_true_one(tmp_path):
    fills = {"a": "2", "b": "-2.5", "c": "-1", "d": "3"}

    async def scenario(sequence):
        account = Account(InMemoryDatabase("acct", Environment.DEMO))
        await account.protect("1")
        for name in sequence:
            await account.fill(name, fills[name], at=ord(name))
        for name in sequence:
            await account.confirm(name, fills[name])
        return await account.whole()

    found = [asyncio.run(scenario(s)) for s in itertools.permutations(fills)]
    assert all(f == found[0] for f in found)
    assert found[0][0][0][0] == 0 and found[0][1] == "2.5"  # a takes nothing, b and c close ours


def test_an_earlier_fill_of_unknown_origin_holds_the_later_ones(account):
    async def scenario():
        await account.protect("1")
        await account.fill("unknown", "2", at=1)
        await account.outside("out", "-2", at=2, times=3)
        assert await account.seen() == (1, 0, 0)
        assert (await account.whole())[4] == ["outside_order:out"]
        await account.confirm("unknown", "2")
        assert await account.seen() == (1, 0, 0) and (await account.whole())[4] == []

    asyncio.run(scenario())


def test_what_we_bought_after_it_was_not_sold_by_it(account):
    """Our own fills are booked at once, so an outside one before them can be known later."""

    async def scenario():
        await account.fill("out", "-1", at=1)
        mine = replace(order(qty="2"), exchange_order_id="own")
        async with account.db.unit_of_work() as u:
            u.orders.put(mine)
            await u.commit()
        await account.fill("own", "2", at=2, link=mine.order_link_id)
        await account.confirm("out", "-1")
        assert await account.seen() == (2, 0, -1)

    asyncio.run(scenario())


@pytest.mark.parametrize("late", [False, True])
def test_an_unknown_sequence_leaves_ours_alone_and_says_so(account, late):
    """Two opposite fills of one moment, or an older one after the newer one is booked."""

    async def scenario():
        await account.protect("1")
        if late:
            await account.outside("in", "2", at=2)
            await account.outside("out", "-2", at=1, times=2)
            held, pending = (1, 0, 2), ["out"]
        else:
            await account.fill("in", "2", at=1)
            await account.fill("out", "-2", at=1)
            await account.confirm("out", "-2")
            await account.confirm("in", "2")
            held, pending = (1, 0, 0), ["in", "out"]
        account.start()
        await account.confirm("out", "-2")
        assert await account.seen() == held
        async with account.db.unit_of_work() as u:
            assert [s.qty for s in u.portfolio.book(S1, BTC).stops] == [1]
            actions = u.portfolio.actions()
            assert not any(a.kind is ActionKind.TRIM_STOP for a in actions)
            assert len([a for a in actions if "sequence" in a.detail]) == 1
            waiting = [f.event for f in u.fills.all() if f.status is FillStatus.PENDING_ATTRIBUTION]
            assert sorted(e.exchange_order_id for e in waiting) == pending
            # Ours is closed by its own stop: now only the sums count, and they are known.
            u.portfolio.put_book(replace(u.portfolio.book(S1, BTC), qty=D(0), avg_price=None))
            await u.commit()
        await account.confirm("out", "-2")
        assert await account.seen() == (0, 0, 0)

    asyncio.run(scenario())


# --- with the synchronizer ----------------------------------------------------------------------


def again(db, clock, svc, router, ex, tmp_path):
    return Synchronizer(
        db.unit_of_work, ex, svc, ProtectiveJournal(tmp_path), clock,
        router.gate.pauses, counter(), POLICY, (BTC,),
    )  # fmt: skip


async def foreign(ex, clock, name, qty, purpose=OrderPurpose.ENTRY):
    stop = Price(D(50 if D(qty) > 0 else 200))
    entry = purpose is OrderPurpose.ENTRY
    result = await ex.place_order(
        OrderRequest(
            name, BTC, Qty(D(qty)), purpose, Price(D(100)),
            limit_price=Price(D(100)) if entry else None,
            stop=StopParameters(stop, "LastPrice") if entry else None,
            expires_at=clock.now() + timedelta(hours=3) if entry else None,
        )
    )  # fmt: skip
    bar(clock, ex)
    return result


@pytest.mark.parametrize("qty", ["3", "-3"])
def test_the_trader_is_held_while_it_is_there_and_returns_after_it(tmp_path, qty):
    async def scenario():
        db, clock, svc, router, ex, sync = setup(tmp_path)
        await start(sync)
        await foreign(ex, clock, "somebody", qty)
        assert not await sync.synchronize()
        assert router.gate.pauses.to_json()  # entries stay closed
        await sync.close()
        clock.advance(timedelta(days=1))
        sync = again(db, clock, svc, router, ex, tmp_path)  # a restart does not adopt it
        assert not await sync.synchronize()
        async with db.unit_of_work() as u:
            assert u.recovery.get("outside:BTCUSDT") == qty
            assert all(f.status is FillStatus.EXTERNAL for f in u.fills.all())
            assert not [b for b in u.portfolio.books() if b.qty]
            books = u.portfolio.books()
        positions = await ex.get_positions()
        assert invariants(books, {p.symbol: p.qty for p in positions})
        await foreign(ex, clock, "somebody-2", str(-D(qty)), OrderPurpose.CLOSE)
        assert not [p for p in await ex.get_positions() if p.qty.value]
        for _ in range(3):
            clock.advance(timedelta(seconds=1))
            done = await sync.synchronize()
        assert done
        async with db.unit_of_work() as u:
            assert not u.recovery.active("outside:") and not u.portfolio.paused(BTC)
        await sync.close()

    asyncio.run(scenario())


def test_ours_keeps_its_stop_while_somebody_adds_and_leaves(tmp_path):
    async def scenario():
        db, clock, svc, router, ex, sync = await filled_account(tmp_path)
        await foreign(ex, clock, "somebody", "2")
        await sync.tick()
        assert not await sync.synchronize()
        async with db.unit_of_work() as u:
            book = next(b for b in u.portfolio.books() if b.qty)
            assert book.qty == 1 and sum(s.qty for s in book.stops) == 1
            assert u.recovery.get("outside:BTCUSDT") == "2" and u.portfolio.paused(BTC)
        await foreign(ex, clock, "somebody-2", "-2", OrderPurpose.CLOSE)
        for _ in range(3):
            clock.advance(timedelta(seconds=1))
            done = await sync.synchronize()
        assert done
        async with db.unit_of_work() as u:
            book = next(b for b in u.portfolio.books() if b.qty)
            assert book.qty == 1 and sum(s.qty for s in book.stops) == 1
            assert not u.portfolio.paused(BTC)
        await sync.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("known_late", [False, True])
def test_the_lookup_books_by_execution_and_not_by_the_last_change_of_an_order(
    tmp_path, monkeypatch, known_late
):
    async def scenario():
        db, clock, svc, router, ex, sync = await filled_account(tmp_path)
        await foreign(ex, clock, "somebody", "2")
        await foreign(ex, clock, "somebody-2", "-2", OrderPurpose.CLOSE)
        history, executions = ex.get_order_history, ex.get_executions

        async def turned(symbol, since):  # the first order was changed last
            return tuple(
                replace(e, event_time=clock.now() if e.order_link_id == "somebody" else since)
                for e in await history(symbol, since)
            )

        async def backwards(symbol, since):
            return tuple(reversed(await executions(symbol, since)))

        monkeypatch.setattr(ex, "get_order_history", turned)
        monkeypatch.setattr(ex, "get_executions", backwards)
        if known_late:  # only the later fill came through the stream
            sync._buffer = deque(
                e for e in sync._buffer if not isinstance(e, ExecutionEvent) or e.qty.value < 0
            )
        for _ in range(3):
            clock.advance(timedelta(seconds=1))
            done = await sync.synchronize()
            async with db.unit_of_work() as u:
                book = next(b for b in u.portfolio.books() if b.qty)
                assert book.qty == 1 and sum(s.qty for s in book.stops) == 1
        assert done
        await sync.close()

    asyncio.run(scenario())


def test_an_outside_quantity_holds_the_trader_even_when_the_sums_agree(tmp_path):
    """Codex's case: the exchange already shows nothing, but the closing fill is not here yet."""

    async def scenario():
        db, clock, svc, router, ex, sync = setup(tmp_path)
        await start(sync)
        account = Account(db)
        account.service = svc
        await account.outside("z", "3")
        for _ in range(3):
            clock.advance(timedelta(seconds=1))
            assert not await sync.synchronize()
            assert any(p["reason"] == "sync" for p in router.gate.pauses.to_json())
            async with db.unit_of_work() as u:
                assert u.portfolio.paused(BTC) and u.portfolio.stop_snapshot_at(BTC)
                at = u.portfolio.stop_snapshot_at(BTC)
            with pytest.raises(ValueError, match="outside position"):
                await svc.recover_system_pause(BTC, Qty(D(0)), at)
        await account.outside("z-2", "-3")
        for _ in range(3):
            clock.advance(timedelta(seconds=1))
            done = await sync.synchronize()
        assert done and not router.gate.pauses.to_json()
        async with db.unit_of_work() as u:
            assert not u.portfolio.paused(BTC)
        await sync.close()

    asyncio.run(scenario())
