"""Retained object lifetimes and bounded housekeeping on synthetic SQLite only."""

import asyncio
import gc
import sqlite3
import weakref
from contextlib import closing
from datetime import UTC, datetime

import pytest

from richletsgo.domain import Environment
from richletsgo.storage.codec import milliseconds
from richletsgo.storage.errors import CommitOutcomeUnknown, StorageError
from richletsgo.storage.sqlite import COMMIT_PRUNE_BATCH, SqliteDatabase

NOW = datetime(2026, 12, 22, tzinfo=UTC)


def test_closed_transactions_release_snapshots_even_without_cyclic_gc(tmp_path):
    async def run():
        db = SqliteDatabase(tmp_path / "repeat.sqlite", "test", Environment.DEMO)
        await db.migrate()
        async with db.unit_of_work() as u:
            for i in range(1000):
                u.recovery.put(f"fixture:{i}", "x" * 512)
            await u.commit()

        # Keep every UoW alive. A memory threshold can miss the bug when GC runs.
        retained, snapshots = [], []
        enabled = gc.isenabled()
        gc.disable()
        try:
            for i in range(40):
                async with db.unit_of_work() as u:
                    retained.append(u)
                    snapshots.extend((weakref.ref(u.state), weakref.ref(u._baseline)))
                    assert len(u.recovery.active("fixture:")) == 1000
                    if i % 3 == 0:
                        u.recovery.put("counter", str(i))
                        await u.commit()
                    elif i % 3 == 1:
                        await u.commit_if_changed()
                    # Third case rolls back via context exit.
                assert all(ref() is None for ref in snapshots)
        finally:
            if enabled:
                gc.enable()

    asyncio.run(run())


@pytest.mark.parametrize("stage", ["before_flush", "after_commit"])
def test_failed_commit_releases_snapshots(tmp_path, stage):
    def fail(point, conn):
        if point == stage:
            conn.execute("SELECT * FROM missing_table")

    async def run():
        db = SqliteDatabase(tmp_path / "failed.sqlite", "test", Environment.DEMO, fault=fail)
        await db.migrate()
        with pytest.raises(CommitOutcomeUnknown if stage == "after_commit" else StorageError):
            async with db.unit_of_work() as u:
                u.recovery.put("large", "x" * 100000)
                await u.commit()
        assert u._working is u._baseline is None
        assert db.entry_paused == (stage == "after_commit")

    asyncio.run(run())


def test_v2_migration_expiry_batches_preserve_pending_and_cutoff(tmp_path):
    async def run():
        db = SqliteDatabase(tmp_path / "old.sqlite", "test", Environment.DEMO, now=lambda: NOW)
        await db.migrate()
        cutoff = milliseconds(NOW) - db.working_set_days * 86400000
        count = 2 * COMMIT_PRUNE_BATCH + 1
        with closing(sqlite3.connect(db.path)) as c:
            c.execute("DROP INDEX uow_commits_expiry")
            c.execute("UPDATE schema_version SET version=2")
            c.executemany(
                "INSERT INTO uow_commits VALUES(?,'test',?)",
                ((f"old-{i}", cutoff - 1) for i in range(count)),
            )
            c.execute("INSERT INTO uow_commits VALUES('edge','test',?)", (cutoff,))
            # More pending rows than one batch, all older than eligible rows.
            for i in range(COMMIT_PRUNE_BATCH + 1):
                txn = f"pending-{i}"
                c.execute("INSERT INTO uow_commits VALUES(?,'test',0)", (txn,))
                db._unknown(txn)
            c.commit()
        await db.migrate()
        await db.migrate()
        with closing(sqlite3.connect(db.path)) as c:
            assert c.execute("SELECT version FROM schema_version").fetchone() == (3,)
            plan = c.execute(
                "EXPLAIN QUERY PLAN SELECT txn_id FROM uow_commits WHERE committed_at<? "
                "ORDER BY committed_at, txn_id LIMIT ?",
                (cutoff, COMMIT_PRUNE_BATCH),
            ).fetchall()
            assert "uow_commits_expiry" in str(plan)

            def old_count():
                return c.execute(
                    "SELECT count(*) FROM uow_commits WHERE committed_at=?", (cutoff - 1,)
                ).fetchone()[0]

            assert old_count() == count
            async with db.unit_of_work() as u:
                await u.commit_if_changed()
            assert old_count() == count
            for expected in (COMMIT_PRUNE_BATCH + 1, 1, 0):
                async with db.unit_of_work() as u:
                    await u.commit()
                assert old_count() == expected
            assert c.execute(
                "SELECT count(*) FROM uow_commits WHERE committed_at=0"
            ).fetchone() == (COMMIT_PRUNE_BATCH + 1,)
            assert c.execute("SELECT count(*) FROM uow_commits WHERE txn_id='edge'").fetchone() == (
                1,
            )
            assert await db.resolve("pending-0")
            db.reconciled("pending-0")
            async with db.unit_of_work() as u:
                await u.commit()
            assert not c.execute("SELECT 1 FROM uow_commits WHERE txn_id='pending-0'").fetchone()
            assert db.entry_paused

    asyncio.run(run())


def test_v003_rolls_back_on_environment_mismatch(tmp_path):
    async def run():
        path = tmp_path / "wrong-env.sqlite"
        db = SqliteDatabase(path, "test", Environment.DEMO)
        await db.migrate()
        with closing(sqlite3.connect(path)) as c:
            c.execute("DROP INDEX uow_commits_expiry")
            c.execute("UPDATE schema_version SET version=2")
            c.execute("INSERT INTO uow_commits VALUES('original','test',0)")
            c.commit()
        with pytest.raises(StorageError, match="environment mismatch"):
            await SqliteDatabase(path, "test", Environment.LIVE).migrate()
        with closing(sqlite3.connect(path)) as c:
            assert c.execute("SELECT version FROM schema_version").fetchone() == (2,)
            assert not c.execute(
                "SELECT 1 FROM sqlite_master WHERE name='uow_commits_expiry'"
            ).fetchone()
            assert c.execute("SELECT txn_id FROM uow_commits").fetchall() == [("original",)]

    asyncio.run(run())


def test_recovery_delta_preserves_archive_replay_and_updates(tmp_path, monkeypatch):
    from richletsgo.storage import sqlite

    async def run():
        db = SqliteDatabase(tmp_path / "history.sqlite", "test", Environment.DEMO)
        await db.migrate()
        key = "boundary_input:2026-01-01T00:00:00+00:00"
        async with db.unit_of_work() as u:
            u.recovery.put(key, '{"original":true}')
            u.recovery.put("mutable:key", "first")
            u.recovery.put("trail:item", "work")
            await u.commit()
        original = sqlite.encode

        def checked(value):
            assert value != '{"original":true}'
            return original(value)

        with monkeypatch.context() as patch:
            patch.setattr(sqlite, "encode", checked)
            async with db.unit_of_work() as u:
                u.recovery.put("mutable:key", "second")
                u.recovery.archive("trail:item")
                await u.commit()
        async with db.unit_of_work() as u:
            assert u.recovery.get(key) == '{"original":true}'
            assert u.recovery.get("mutable:key") == "second"
            assert not u.recovery.active("trail:") and u.recovery.get("trail:item") == "work"
            with pytest.raises(StorageError):
                u.recovery.put(key, "conflict")
            u.recovery.put("trail:item", "again")
            await u.commit()
        async with db.unit_of_work() as u:
            assert u.recovery.active("trail:") == (("trail:item", "again"),)

    asyncio.run(run())
