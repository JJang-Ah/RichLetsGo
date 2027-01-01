"""Orders of somebody else on our account: counted, never adopted, and never a dead end."""

import asyncio
import random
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
from richletsgo.portfolio.models import StopParameters, StrategyBook
from richletsgo.portfolio.service import PortfolioService, invariants
from richletsgo.storage.contracts import FillStatus
from richletsgo.storage.memory import InMemoryDatabase
from richletsgo.storage.sqlite import SqliteDatabase

S1, S2 = StrategyId.S1, StrategyId.S2


class Account:
    """The real service on one of the two stores. Every `outside` is a confirmed foreign order."""

    def __init__(self, db):
        self.db, self.clock, self.ids = db, ManualClock(NOW), counter()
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

    async def outside(self, name, qty, *, times=1, fee="0.3"):
        foreign = replace(
            order(purpose=OrderPurpose.CLOSE, qty=qty), order_link_id=None, exchange_order_id=name
        )
        fill = ExecutionEvent(
            "fill-" + name, None, name, BTC, Qty(D(qty)), Price(D(110)), D(fee), NOW, False
        )
        for _ in range(times):
            await self.service.on_execution(fill)
            await self.service.on_order(
                order_event(foreign, state=OrderState.FILLED, cumulative=str(abs(D(qty)))),
                reference_price=Price(D(110)),
                lookup_confirmed=True,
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
