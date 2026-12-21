"""Auditable trade attribution and deterministic SQLite artifacts."""

import os
import sqlite3
import tempfile
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from richletsgo.trade_ledger import Trade as Trade
from richletsgo.trade_ledger import TradeLedger as TradeLedger

from .codec import digest, encode, primitive


@dataclass(frozen=True, slots=True)
class BacktestResult:
    status: str
    issues: tuple[Any, ...]
    trades: tuple[dict[str, Any], ...]
    orders: tuple[Any, ...]
    executions: tuple[Any, ...]
    decisions: tuple[Any, ...]
    equity: tuple[dict[str, Any], ...]
    pauses: tuple[dict[str, Any], ...]
    trace: tuple[dict[str, Any], ...]
    metadata: dict[str, Any]
    remaining_positions: tuple[Any, ...]

    @property
    def result_hash(self) -> str:
        content = primitive(self)
        content["metadata"].pop("executed_at", None)
        return digest(content)

    def save(self, directory: Path) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / (self.result_hash + ".sqlite3")
        fd, temporary = tempfile.mkstemp(prefix="result-", suffix=".sqlite3", dir=directory)
        os.close(fd)
        temp = Path(temporary)
        try:
            with closing(sqlite3.connect(temp)) as db, db:
                db.execute("CREATE TABLE metadata (key TEXT PRIMARY KEY, value_json TEXT NOT NULL)")
                metadata = dict(
                    self.metadata,
                    status=self.status,
                    result_hash=self.result_hash,
                    remaining_positions=self.remaining_positions,
                )
                db.executemany(
                    "INSERT INTO metadata VALUES (?,?)",
                    [(k, encode(v)) for k, v in metadata.items()],
                )
                for name in (
                    "issues",
                    "trades",
                    "orders",
                    "executions",
                    "decisions",
                    "equity",
                    "pauses",
                    "trace",
                ):
                    # Identifiers are this fixed internal list, never caller input.
                    db.execute(
                        f"CREATE TABLE {name} (sequence INTEGER PRIMARY KEY, data_json TEXT NOT NULL)"
                    )
                    db.executemany(
                        f"INSERT INTO {name} VALUES (?,?)",
                        [(i, encode(row)) for i, row in enumerate(getattr(self, name))],
                    )
            os.replace(temp, target)
        finally:
            temp.unlink(missing_ok=True)
        return target
