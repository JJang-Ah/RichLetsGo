"""Read-only view of the frozen D98 design dataset, opened only after it proves its identity."""

import hashlib
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from richletsgo.research.d101.execution import verify_frozen_dataset
from richletsgo.research.d101.models import D98_DATA_HASH, D98_FREEZE_DIGEST, D98_POOL_DIGEST

from .contracts import ContractId


class D98Source:
    def __init__(self, path: Path, sha256: str) -> None:
        self.sha256 = sha256
        self.db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)

    def turnover(self, contract: ContractId, start: int, end: int) -> dict[int, str]:
        return dict(self._bars("turnover", contract, start, end))

    def candles(self, contract: ContractId, start: int, end: int) -> dict[int, tuple[str, ...]]:
        """Open, high, low, close, volume and turnover by hour."""
        return {
            row[0]: row[1:]
            for row in self._bars("open,high,low,close,volume,turnover", contract, start, end)
        }

    def settlements(self, contract: ContractId, start: int, end: int) -> list[int]:
        return [
            r[0]
            for r in self.db.execute(
                "SELECT time FROM funding WHERE symbol=? AND time>=? AND time<? ORDER BY time",
                (contract.symbol, start, end),
            )
        ]

    def funding(self, contract: ContractId, start: int, end: int) -> Iterator[Any]:
        """Settlement times with their confirmed rates."""
        yield from self.db.execute(
            "SELECT time,rate FROM funding WHERE symbol=? AND time>=? AND time<? ORDER BY time",
            (contract.symbol, start, end),
        )

    def _bars(self, columns: str, contract: ContractId, start: int, end: int) -> Iterator[Any]:
        yield from self.db.execute(
            f"SELECT start,{columns} FROM bars_1h "
            "WHERE symbol=? AND start>=? AND start<? ORDER BY start",
            (contract.symbol, start, end),
        )


@contextmanager
def verified_d98(
    pool: dict[str, Any],
    audit: dict[str, Any],
    path: Path,
    *,
    workers: int = 1,
    freeze: str = D98_FREEZE_DIGEST,
    pool_digest: str = D98_POOL_DIGEST,
    data_hash: str = D98_DATA_HASH,
) -> Iterator[D98Source]:
    """An unchanged file is not enough: freeze, pool and recomputed content must match too."""
    before = file_sha256(path)
    verify_frozen_dataset(
        pool,
        audit,
        path,
        workers=workers,
        expected_freeze=freeze,
        expected_pool_digest=pool_digest,
        expected_data_hash=data_hash,
    )
    wal = path.with_name(path.name + "-wal")
    if wal.exists() and wal.stat().st_size:
        raise ValueError("D98 dataset has uncommitted changes")
    source = D98Source(path, before)
    try:
        yield source
    finally:
        source.db.close()
    if file_sha256(path) != before:
        raise ValueError("D98 dataset changed while it was being read")


def file_sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()
