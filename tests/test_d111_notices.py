"""Synthetic D111 fill notification ordering and receipt lookup regressions."""

import asyncio
import sqlite3
from dataclasses import replace
from datetime import timedelta

import pytest
from test_oms import execution, order
from test_telegram import runtime

from richletsgo.domain import StrategyId
from richletsgo.storage.contracts import FillRecord, FillStatus
from richletsgo.storage.errors import CommitOutcomeUnknown, StorageError
from richletsgo.storage.sqlite import SqliteUnitOfWork


def booked(at, identity):
    return FillRecord(
        execution(order(), exec_id=identity, at=at), FillStatus.BOOKED, None, StrategyId.S1
    )


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
def test_tied_and_late_fills_survive_full_queue_and_restart(tmp_path, backend):
    async def run():
        db, _, clock, bot, tg, _ = await runtime(tmp_path, backend)
        tg.policy = replace(tg.policy, queue_limit=2)
        at = clock.now()
        async with db.unit_of_work() as u:
            for identity in ("one", "two", "three"):
                u.fills.add(booked(at, identity))
            await u.commit()
        await tg.scheduled_once()
        await tg.scheduled_once()
        await tg.send_once()
        assert len(bot.sent) == 2
        tg.boot = "next"
        async with db.unit_of_work() as u:
            u.fills.add(booked(at - timedelta(hours=1), "late"))
            await u.commit()
        await tg.scheduled_once()
        await tg.send_once()
        await tg.scheduled_once()
        await tg.send_once()
        assert len(bot.sent) == 4
        assert all(
            identity in row["text"]
            for identity, row in zip(("one", "two", "three", "late"), bot.sent, strict=True)
        )

    asyncio.run(run())


def test_full_queue_no_lookups_then_advance_past_archive_batch(tmp_path, monkeypatch):
    async def run():
        db, _, clock, _, tg, _ = await runtime(tmp_path)
        tg.policy = replace(tg.policy, queue_limit=1)
        sizes = []
        lookup = SqliteUnitOfWork.archived_outbox_keys

        async def counted(u, keys):
            sizes.append(len(keys))
            return await lookup(u, keys)

        monkeypatch.setattr(SqliteUnitOfWork, "archived_outbox_keys", counted)
        async with db.unit_of_work() as u:
            for i in range(65):
                u.fills.add(booked(clock.now(), str(i)))
                if i < 64:
                    k = tg._outbox_key(f"execution:{i}", 1)
                    u.recovery.put(k, '{"delivery":"sent"}')
                    u.recovery.archive(k)
            await u.commit()
        await tg.scheduled_once()
        assert sizes == [192, 3]
        sizes.clear()
        await tg.scheduled_once()
        assert sizes == []
        async with db.unit_of_work() as u:
            assert [k for k, _ in u.recovery.active("telegram_outbox:")] == [
                tg._outbox_key("execution:64", 1)
            ]

    asyncio.run(run())


def test_lookup_failure_rolls_back_and_unknown_commit_does_not_duplicate(tmp_path, monkeypatch):
    async def run():
        db, _, clock, bot, tg, _ = await runtime(tmp_path)
        async with db.unit_of_work() as u:
            u.fills.add(booked(clock.now(), "first"))
            await u.commit()

        original = SqliteUnitOfWork.archived_outbox_keys

        async def deny(u, keys):
            def install():
                u._connection.set_authorizer(
                    lambda op, table, *_: (
                        sqlite3.SQLITE_DENY
                        if op == sqlite3.SQLITE_READ and table == "recovery_archive"
                        else sqlite3.SQLITE_OK
                    )
                )

            await db._submit(install)
            return await original(u, keys)

        with monkeypatch.context() as mock:
            mock.setattr(SqliteUnitOfWork, "archived_outbox_keys", deny)
            with pytest.raises(StorageError):
                await tg.scheduled_once()

        def unknown(stage, conn):
            if stage == "after_commit":
                raise sqlite3.OperationalError("synthetic")

        db.fault = unknown
        with pytest.raises(CommitOutcomeUnknown) as err:
            await tg.scheduled_once()
        db.fault = None
        assert await db.resolve(err.value.txn_id)
        await tg.scheduled_once()
        await tg.send_once()
        await tg.scheduled_once()
        await tg.send_once()
        assert len(bot.sent) == 1

    asyncio.run(run())


def test_writer_arriving_during_receipt_lookup_is_seen_next_cycle(tmp_path, monkeypatch):
    async def run():
        db, _, clock, bot, tg, _ = await runtime(tmp_path)
        started, release = asyncio.Event(), asyncio.Event()
        original = SqliteUnitOfWork.archived_outbox_keys

        async def insert(identity):
            async with db.unit_of_work() as u:
                u.fills.add(booked(clock.now(), identity))
                await u.commit()

        async def wait(u, keys):
            started.set()
            await release.wait()
            return await original(u, keys)

        await insert("first")
        monkeypatch.setattr(SqliteUnitOfWork, "archived_outbox_keys", wait)
        cycle = asyncio.create_task(tg.scheduled_once())
        await asyncio.wait_for(started.wait(), 5)
        writer = asyncio.create_task(insert("second"))
        await asyncio.sleep(0)
        assert not writer.done()
        release.set()
        await asyncio.wait_for(asyncio.gather(cycle, writer), 5)
        await tg.send_once()
        assert len(bot.sent) == 1
        await tg.scheduled_once()
        await tg.send_once()
        assert len(bot.sent) == 2 and "second" in bot.sent[-1]["text"]

    asyncio.run(run())
