"""Same-tick database failure checks on a flat, idle synthetic account."""

import asyncio
import sqlite3
from collections import Counter
from datetime import timedelta
from time import perf_counter

import pytest
from test_m304_trader import SYMBOLS, virtual_runtime

from richletsgo.domain import StrategyId
from richletsgo.storage.errors import CommitOutcomeUnknown


async def probe(folder, mode, index):
    db, clock, trader, _, _, sync = await virtual_runtime(folder, "sqlite")
    stages = Counter()
    try:
        assert await trader.boot()
        await sync.tick()
        clock.advance(timedelta(seconds=1))

        def blocked():
            return any(
                p.reason == "db" for p in trader.gate.pauses.blocking(StrategyId.S1, SYMBOLS[0])
            )

        assert not blocked()

        def fail(stage, connection):
            stages[stage] += 1
            if mode == "open" and stage == "before_begin" and stages[stage] == index:
                connection.execute("SELECT * FROM absent_synthetic_table")
            if mode == "write" and stage == "before_flush" and stages[stage] == index:
                connection.execute("PRAGMA query_only=ON")
            if mode == "unknown" and stage == "after_commit":
                raise sqlite3.OperationalError("synthetic outcome")

        db.fault = fail
        start = perf_counter()
        await sync.tick()
        ms = (perf_counter() - start) * 1000
        assert blocked() == bool(mode)
        assert db.unit_of_work().entry_paused == (mode == "unknown")
        return dict(stages=stages, ms=ms)
    finally:
        db.fault = None
        await trader.close()


@pytest.mark.parametrize("mode,count", [("open", 10), ("write", 7), ("unknown", 1)])
def test_each_idle_db_failure_blocks_before_tick_returns(tmp_path, mode, count):
    async def run():
        for i in range(1, count + 1):
            result = await probe(tmp_path / str(i), mode, i)
            stage = {"open": "before_begin", "write": "before_flush", "unknown": "after_commit"}[
                mode
            ]
            assert result["stages"][stage] == i

    asyncio.run(run())


def test_idle_tick_keeps_all_probes_and_durable_barriers(tmp_path):
    stages = asyncio.run(probe(tmp_path, "", 0))["stages"]
    assert stages["before_begin"] == 10
    assert stages["before_flush"] == 7
    assert stages["after_commit"] == 4


def test_conditional_commit_persists_changes_and_preserves_uncertainty(tmp_path):
    async def run():
        db, clock, trader, _, _, sync = await virtual_runtime(tmp_path, "sqlite")
        try:
            assert await trader.boot()
            old = db.last_commit_at
            clock.advance(timedelta(seconds=1))
            async with db.unit_of_work() as u:
                await u.commit_if_changed()
            assert db.last_commit_at == old

            def fail(stage, connection):
                if stage == "after_commit":
                    raise sqlite3.OperationalError("synthetic")

            db.fault = fail
            with pytest.raises(CommitOutcomeUnknown) as failure:
                async with db.unit_of_work() as u:
                    u.recovery.put("history_gap:BTCUSDT", "unresolved")
                    await u.commit_if_changed()
            db.fault = None
            assert db.unit_of_work().entry_paused
            assert await db.resolve(failure.value.txn_id)
            async with db.unit_of_work() as u:
                assert u.recovery.get("history_gap:BTCUSDT") == "unresolved"
        finally:
            await trader.close()

    asyncio.run(run())
