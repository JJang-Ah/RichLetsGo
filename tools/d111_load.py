"""Run via python tools/d111_load.py in a dev install. Synthetic SQLite only."""

import asyncio
import ctypes as ct
import json
import sys
import tempfile
from contextlib import ExitStack
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from time import perf_counter
from unittest.mock import patch

from d111_baseline import MIB, p95, restrict


def peak_mib():
    # GetProcessMemoryInfo, working-set high water mark for this load driver.
    counters = (ct.c_size_t * 10)()
    counters[0] = ct.sizeof(counters)
    if ct.sizeof(ct.c_size_t) != 8 or not ct.windll.psapi.GetProcessMemoryInfo(
        ct.c_void_p(-1), ct.byref(counters), ct.sizeof(counters)
    ):
        raise RuntimeError("requires Win64 process counters")
    return counters[1] / MIB


def distribution(samples):
    return {"n": len(samples), "p95_ms": p95(samples), "max_ms": max(samples)}


async def notifications(folder, old, recent):
    from test_oms import execution, order
    from test_telegram import runtime

    from richletsgo.domain import StrategyId
    from richletsgo.storage import sqlite
    from richletsgo.storage.contracts import FillRecord, FillStatus

    db, _, clock, _, tg, _ = await runtime(folder)
    now = clock.now()
    past = now - timedelta(days=9)
    base = order()

    def item(i, at, pending=False):
        event = execution(base, exec_id=f"{i:08d}", at=at)
        record = FillRecord(
            event,
            FillStatus.PENDING_ATTRIBUTION if pending else FillStatus.BOOKED,
            None,
            None if pending else StrategyId.S1,
        )
        return (
            "acct",
            sqlite.encode(event.exec_id),
            sqlite.encode(record),
            sqlite.milliseconds(at),
            int(pending),
        )

    def seed():
        with db._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT INTO fills VALUES(?,?,?,?,?)", item(0, past, True))
            conn.executemany(
                "INSERT INTO fills VALUES(?,?,?,?,?)",
                (item(i, past if i <= old else now) for i in range(1, old + recent + 1)),
            )
        conn.close()

    await db._exclusive(seed)
    locks = []
    start = 0
    original_verify = db._verify

    def verify(conn):
        locks.append(1000 * (perf_counter() - start))
        return original_verify(conn)

    db._verify = verify

    def hook(stage, conn):
        nonlocal start
        if stage == "before_begin":
            start = perf_counter()

    db.fault = hook
    loads = []
    original = sqlite.SqliteUnitOfWork._open_load

    def instrument(u):
        original(u)
        loads.append([len(u.state.fills), len(u._recovery_keys)])

    latencies = []
    batches: list[list[int]] = []
    lookup = getattr(sqlite.SqliteUnitOfWork, "archived_outbox_keys", None)

    async def counted(u, keys):
        batches[-1].append(len(keys))
        return await lookup(u, keys)

    with ExitStack() as stack:
        stack.enter_context(patch.object(sqlite.SqliteUnitOfWork, "_open_load", instrument))
        if lookup is not None:
            stack.enter_context(
                patch.object(sqlite.SqliteUnitOfWork, "archived_outbox_keys", counted)
            )
        for _ in range(5):
            batches.append([])
            t = perf_counter()
            await tg.scheduled_once()
            latencies.append(1000 * (perf_counter() - t))
    async with db.unit_of_work() as u:
        pending = u.recovery.get(tg._outbox_key("pending:00000000", 1))
        if not pending or len(u.fills.all()) != recent + 1:
            raise RuntimeError("lost active fill or incorrect cutoff")
        queued = len(u.recovery.active("telegram_outbox:"))
    return dict(
        old=old,
        recent=recent,
        queue=queued,
        loads=loads,
        receipt_batches=batches,
        begin=distribution(locks[:-1]),
        enqueue=distribution(latencies),
    )


async def replay(folder):
    from test_m304_trader import SYMBOLS, Interval, T, candle, virtual_runtime

    from richletsgo.backtest.codec import digest

    db, clock, trader, inputs, exchange, sync = await virtual_runtime(folder, "sqlite")

    async def timed(op):
        start = perf_counter()
        result = await op
        if result is False:
            raise RuntimeError("operation failed")
        return 1000 * (perf_counter() - start)

    try:
        await timed(trader.boot())
        for s in SYMBOLS:
            for interval in (Interval.HOUR, Interval.DAY):
                await trader.accept(candle(s, interval))
        boundary = await timed(trader.step())
        exchange.disconnect()
        if trader.can_enter():
            raise RuntimeError("disconnected gate open")
        clock.set(T + timedelta(minutes=1))
        for s in SYMBOLS:
            exchange.advance_bar(candle(s, Interval.MINUTE, clock.now()))
        clock.set(T + timedelta(minutes=1, seconds=1))
        exchange.reconnect()
        start = perf_counter()
        attempts = 0
        while attempts < 3:
            attempts += 1
            if await sync.synchronize():
                break
            clock.set(clock.now() + timedelta(seconds=1))
        else:
            raise RuntimeError("failed to reconcile")
        reconciliation = 1000 * (perf_counter() - start)
        clock.set(clock.now() + timedelta(seconds=1))
        stops = [await timed(sync._query_stops(s, T)) for s in SYMBOLS]
        from richletsgo.portfolio.funding import allocate, position_snapshot

        settled = T + timedelta(hours=1)
        clock.set(settled)
        async with db.unit_of_work() as u:
            position_snapshot(u, settled, SYMBOLS[0])
            for _ in range(2):
                allocate(u, "test-payment", SYMBOLS[0], Decimal("0.3"), settled)
            await u.commit()
        async with db.unit_of_work() as u:
            state = [u.decisions.all(), u.fills.all(), u.portfolio.books()]
            if sum(b.funding for b in state[2]) != Decimal("0.3"):
                raise RuntimeError("funding not allocated exactly once")
            if len(state[1]) != 4 or sum(len(b.stops) for b in state[2]) != 4:
                raise RuntimeError("fixture did not fill with attached protection")
            before = digest(state)
        await trader.close()
        db, clock, trader, _, _, sync = await virtual_runtime(folder, "sqlite")
        clock.set(settled)
        exchange.clock = clock
        sync.gateway = sync.sender.gateway = exchange
        if trader.can_enter():
            raise RuntimeError("premature readiness")
        restart = await timed(trader.boot())
        async with db.unit_of_work() as u:
            after = digest([u.decisions.all(), u.fills.all(), u.portfolio.books()])
            if before != after:
                raise RuntimeError("book changed on restart")
        return dict(
            attempts=attempts,
            boundary=boundary,
            reconcile=reconciliation,
            stop_checks=stops,
            restart=restart,
            digest=after,
        )
    finally:
        await trader.close()


async def run():
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        runs = [await replay(root / f"replay{n}") for n in range(3)]
        if len({r["digest"] for r in runs}) != 1:
            raise RuntimeError("non-deterministic replay")
        print(
            json.dumps(
                dict(
                    replays=runs,
                    latency={
                        k: distribution([r[k] for r in runs])
                        for k in ("boundary", "reconcile", "restart")
                    },
                    stop_latency=distribution([v for r in runs for v in r["stop_checks"]]),
                )
            ),
            flush=True,
        )
        for old in (0, 10000, 100000):
            for recent in (0, 1000):
                report = await notifications(root / f"{old}-{recent}", old, recent)
                report["driver_peak_mib"] = peak_mib()
                print(json.dumps(report), flush=True)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
    sys.addaudithook(restrict)
    asyncio.run(run())
