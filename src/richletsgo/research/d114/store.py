"""One SQLite file per market. Rows are immutable decimal text; pages make runs resumable."""

import hashlib
import json
import sqlite3
from collections.abc import Iterator
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from richletsgo.backtest.codec import encode

from .contracts import ContractId
from .rules import COMMON_HASH, InputError, Market

KEY = "symbol TEXT, launch INTEGER, time INTEGER"
SERIES = {
    "trade5": ("open", "high", "low", "close", "volume", "turnover"),
    "trade60": ("open", "high", "low", "close", "volume", "turnover"),
    "mark5": ("open",),
    "funding": ("rate",),
}


class Store:
    def __init__(self, path: Path, market: Market, *, readonly: bool = False) -> None:
        if path.name != f"d114-{market.name}.sqlite":
            raise ValueError(f"{market.name} data lives only in d114-{market.name}.sqlite")
        self.path = path
        self.market = market
        if readonly:
            self.db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            self.db = sqlite3.connect(path)
            self.db.execute("PRAGMA journal_mode=WAL")
            for name, columns in SERIES.items():
                values = ", ".join(f"{c} TEXT NOT NULL" for c in columns)
                self.db.execute(
                    f"CREATE TABLE IF NOT EXISTS {name} "
                    f"({KEY}, {values}, PRIMARY KEY(symbol,launch,time)) WITHOUT ROWID"
                )
            for name in ("documents", "pages", "identity"):
                self.db.execute(
                    f"CREATE TABLE IF NOT EXISTS {name} (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
                )
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS log (id INTEGER PRIMARY KEY, value TEXT NOT NULL)"
            )
            self.db.commit()
            self.bind("market", market.name)
            self.bind("common_hash", COMMON_HASH)
        if self.identity("market") != market.name or self.identity("common_hash") != COMMON_HASH:
            self.db.close()
            raise ValueError("database belongs to another market or rule version")

    def close(self) -> None:
        self.db.close()

    def identity(self, key: str) -> str | None:
        return self._value("identity", key)

    def bind(self, key: str, value: str) -> None:
        """Write once; a different value means another dataset."""
        old = self.identity(key)
        if old == value:
            return
        if old is not None:
            raise ValueError(f"database {key} mismatch")
        self._mutable()
        with self.db:
            self.db.execute("INSERT INTO identity VALUES (?,?)", (key, value))

    def freeze(self, registration: str) -> None:
        self.bind("frozen", registration)

    def document(self, key: str) -> Any:
        text = self._value("documents", key)
        return None if text is None else json.loads(text)

    def save_document(self, key: str, value: Any) -> None:
        text = encode(value)
        old = self._value("documents", key)
        if old == text:
            return
        if old is not None:
            raise ValueError(f"{key} already exists; start a new database instead of mixing")
        self._mutable()
        with self.db:
            self.db.execute("INSERT INTO documents VALUES (?,?)", (key, text))

    def log(self, value: dict[str, Any]) -> None:
        with self.db:
            self.db.execute("INSERT INTO log(value) VALUES (?)", (encode(value),))

    def events(self, name: str) -> int:
        return sum(
            json.loads(text)["event"] == name
            for (text,) in self.db.execute("SELECT value FROM log")
        )

    def page(self, key: str) -> dict[str, Any] | None:
        text = self._value("pages", key)
        return None if text is None else dict(json.loads(text))

    def pages(self) -> Iterator[dict[str, Any]]:
        for (text,) in self.db.execute("SELECT value FROM pages ORDER BY key"):
            yield json.loads(text)

    def put(
        self,
        series: str,
        contract: ContractId,
        rows: list[list[str]],
        page: str,
        info: dict[str, Any],
    ) -> None:
        """Rows and their page checkpoint commit together; a changed value is refused."""
        self._mutable()
        columns = SERIES[series]
        values = [
            (contract.symbol, contract.launch, int(row[0]), *map(plain, row[1 : len(columns) + 1]))
            for row in rows
        ]
        if any(len(v) != len(columns) + 3 for v in values):
            raise InputError(f"short {series} row")
        for row in rows:
            self.market.segment_of(int(row[0]), int(row[0]) + 1)
        marks = ",".join("?" * (len(columns) + 3))
        with self.db:
            for value in values:
                old = self.db.execute(
                    f"SELECT * FROM {series} WHERE symbol=? AND launch=? AND time=?", value[:3]
                ).fetchone()
                if old is not None and old != value:
                    raise InputError(f"conflicting {series} row: {contract.text()} {value[2]}")
                if old is None:
                    self.db.execute(f"INSERT INTO {series} VALUES ({marks})", value)
            self.db.execute("INSERT OR REPLACE INTO pages VALUES (?,?)", (page, encode(info)))

    def rows(
        self, series: str, contract: ContractId, start: int, end: int
    ) -> Iterator[tuple[Any, ...]]:
        """(time, values as text...) for start <= time < end, inside one allowed window."""
        self.market.segment_of(start, end)
        columns = ",".join(SERIES[series])
        yield from self.db.execute(
            f"SELECT time,{columns} FROM {series} "
            "WHERE symbol=? AND launch=? AND time>=? AND time<? ORDER BY time",
            (contract.symbol, contract.launch, start, end),
        )

    def times(self, series: str, contract: ContractId, start: int, end: int) -> list[int]:
        self.market.segment_of(start, end)
        return [
            r[0]
            for r in self.db.execute(
                f"SELECT time FROM {series} "
                "WHERE symbol=? AND launch=? AND time>=? AND time<? ORDER BY time",
                (contract.symbol, contract.launch, start, end),
            )
        ]

    def summary(self) -> dict[str, dict[str, Any]]:
        """Rows and content hash of every stored series."""
        result = {}
        for series in SERIES:
            hasher, rows = hashlib.sha256(), 0
            for row in self.db.execute(f"SELECT * FROM {series} ORDER BY symbol,launch,time"):
                hasher.update((encode(row) + "\n").encode())
                rows += 1
            result[series] = {"rows": rows, "sha256": hasher.hexdigest()}
        return result

    def data_hash(self) -> str:
        hasher = hashlib.sha256()
        for series in SERIES:
            for row in self.db.execute(f"SELECT * FROM {series} ORDER BY symbol,launch,time"):
                hasher.update((encode([series, *row]) + "\n").encode())
        for row in self.db.execute("SELECT * FROM documents ORDER BY key"):
            hasher.update((encode(["document", *row]) + "\n").encode())
        return hasher.hexdigest()

    def _mutable(self) -> None:
        if self.identity("frozen") is not None:
            raise ValueError("registered dataset is frozen")

    def _value(self, table: str, key: str) -> str | None:
        row = self.db.execute(f"SELECT value FROM {table} WHERE key=?", (key,)).fetchone()
        return None if row is None else str(row[0])


def plain(text: str) -> str:
    """Canonical decimal text, so 1.50 and 1.5 are the same stored value."""
    try:
        value = Decimal(text)
    except InvalidOperation as exc:
        raise InputError("non-numeric market value") from exc
    if not value.is_finite():
        raise InputError("non-finite market value")
    result = format(value, "f")
    if "." in result:
        result = result.rstrip("0").rstrip(".")
    return "0" if result in {"-0", ""} else result
