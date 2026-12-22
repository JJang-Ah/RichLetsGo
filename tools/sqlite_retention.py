"""Windows synthetic Trader regression. No input path or real credentials."""

import argparse
import asyncio
import json
import sqlite3
import sys
import tempfile
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from statistics import median
from time import perf_counter

import d111_baseline as bench

from richletsgo.domain import Environment
from richletsgo.storage.codec import encode
from richletsgo.storage.sqlite import SqliteDatabase


def seed(path):
    end = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
    now = int(end.timestamp() * 1000)

    def rows():
        for i in range(700):
            at = end - timedelta(hours=i)
            stamp = at.isoformat()
            yield "boundary_input:" + stamp, encode({"at": at, "fixture": "x" * 1024})
            yield "boundary_input:" + stamp + ":account", encode(())
            yield "boundary_output:" + stamp, encode(())
            for step in ("fills", "funding", "account", "signals"):
                yield f"boundary_checkpoint:{stamp}:{step}", "true"
            for symbol in ("BTCUSDT", "ETHUSDT"):
                yield f"position_snapshot:{stamp}:{symbol}", "{}"
        yield "trader:last_boundary", end.isoformat()

    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executemany(
            "INSERT INTO recovery_active VALUES('synthetic',?,?,?,1)",
            ((encode(key), encode(value), now) for key, value in rows()),
        )
        conn.execute(
            "WITH RECURSIVE n(x) AS (VALUES(1) UNION ALL SELECT x+1 FROM n WHERE x<930000) "
            "INSERT INTO uow_commits SELECT printf('%032x',x),'synthetic',? FROM n",
            (now,),
        )


async def storage_trial(path, expired):
    from d111_load import peak_mib

    db = SqliteDatabase(path, "synthetic", Environment.DEMO)
    await db.migrate()
    if expired:
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute(
                "WITH RECURSIVE n(x) AS (VALUES(1) UNION ALL SELECT x+1 FROM n WHERE x<1600000) "
                "INSERT INTO uow_commits SELECT printf('%032x',x),'synthetic',0 FROM n"
            )
        db._unknown(f"{1:032x}")
    else:
        seed(path)
    initial = peak_mib()
    times = []
    for i in range(1 if expired else 100):
        start = perf_counter()
        async with db.unit_of_work() as u:
            u.recovery.put("fixture:counter", str(i))
            await u.commit()
        times.append(1000 * (perf_counter() - start))
    peak = peak_mib()
    with closing(sqlite3.connect(path)) as conn:
        remaining = conn.execute(
            "SELECT COUNT(*) FROM uow_commits WHERE committed_at=0"
        ).fetchone()[0]
    if expired and not await db.resolve(f"{1:032x}"):
        raise RuntimeError("lost pending outcome")
    return {
        "commits": len(times),
        "median_ms": median(times),
        "max_ms": max(times),
        "pre_ws_peak_mib": initial,
        "ws_peak_mib": peak,
        "remaining_expired": remaining,
    }


def summarize(result):
    points = [roles[0] for _, roles in result["samples"]]
    private = [p[2] for p in points]
    windows = [median(private[i : i + 60]) for i in range(0, len(points) - 1, 60)]
    return {
        "ready_s": result["ready_s"],
        "checks": result["checks"],
        "trader_private_minute_medians_mib": windows,
        "trader_private_peak_mib": max(private),
        "trader_ws_peak_mib": max(p[1] for p in points),
        "trader_private_end_mib": private[-1],
        "combined": result["summary"],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify", action="store_true")
    parser.add_argument("--storage", choices=("repeat", "expiry"))
    args = parser.parse_args()
    sys.addaudithook(bench.restrict)
    with tempfile.TemporaryDirectory() as tmp:
        if args.storage:
            result = asyncio.run(
                storage_trial(Path(tmp) / "trial.sqlite", args.storage == "expiry")
            )
            print(json.dumps(result))
            return
        result = bench.trial(Path(tmp), False, 120, 600, seed=seed)
    summary = summarize(result)
    print(json.dumps(summary), flush=True)
    # Synthetic regression guard, independent of D111 empty-database targets.
    medians = summary["trader_private_minute_medians_mib"]
    if args.verify and (
        summary["trader_private_peak_mib"] > 256 or median(medians[-3:]) > median(medians[:3]) + 16
    ):
        raise SystemExit("loaded Trader memory regression")


if __name__ == "__main__":
    main()
