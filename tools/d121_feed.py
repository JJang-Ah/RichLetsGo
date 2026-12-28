"""Public Bybit data for the D121 record: fetch it, keep it, and prove what is missing.

The rules are in docs/tasks/M2-22b-forward-record.md. Everything received is only added to one
local SQLite file, and the ledgers are computed from that file alone. No keys and no orders.
Hours count from 2021-11-01 00:00 UTC, as in d121_replay.
"""

import csv
import hashlib
import http.client
import json
import re
import sqlite3
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import astuple, dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import d121_rules as rules
import numpy as np

HOUR_MS = 3_600_000
ORIGIN = 1_635_724_800_000  # 2021-11-01
API = "https://api.bybit.com/v5/"
PAUSE = 0.12  # between requests: the trader shares this address and its limit
Bar = tuple[float, float, float, float, float]  # open, high, low, close, turnover

SCHEMA = """
create table if not exists bars(
  symbol text, hour int, open real, high real, low real, close real, turnover real,
  primary key(symbol, hour)) without rowid;
create table if not exists funding(
  symbol text, hour int, rate real, primary key(symbol, hour)) without rowid;
create table if not exists schedule(
  symbol text, hour int, next int, every int, primary key(symbol, hour)) without rowid;
create table if not exists documents(
  sha text primary key, kind text, url text, published int, fetched int, body blob);
create table if not exists ends(
  symbol text primary key, end_ms int, notice text, page text, proven int);
create table if not exists limits(
  week int, symbol text, step text, minimum text, notional text, largest text, fetched int,
  primary key(week, symbol)) without rowid;
create table if not exists weeks(hour int primary key, body text);
create table if not exists base(hour int primary key, body text);
create table if not exists campaign(
  id int primary key, commit_sha text, start int, recorded int);
"""


class Later(rules.Hold):
    """Nothing is wrong yet: the exchange has not published it, or did not answer."""


def hour_of(ms: int) -> int:
    return (ms - ORIGIN) // HOUR_MS


def end_hour(ms: int) -> int:
    """First hour without a full bar for a contract that ended at `ms`."""
    return -((ORIGIN - ms) // HOUR_MS)


def stamp(hour: int) -> str:
    return datetime.fromtimestamp((ORIGIN + hour * HOUR_MS) / 1000, UTC).strftime("%Y-%m-%dT%H:%MZ")


# --- network --------------------------------------------------------------------------------


def download(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "python"})
    for attempt in range(4):
        time.sleep(PAUSE)
        try:
            with urllib.request.urlopen(request, timeout=20) as reply:
                body: bytes = reply.read()
                return body
        except (OSError, http.client.HTTPException) as problem:
            if isinstance(problem, urllib.error.HTTPError) and problem.code in (403, 404):
                break
            time.sleep(1 + attempt)
    raise Later(f"no answer from {url.split('?')[0]}")


def ask(path: str, fetch: Callable[[str], bytes] = download) -> dict[str, Any]:
    for wait in (2, 5, 10, 0):
        try:
            body = json.loads(fetch(API + path))
        except ValueError:
            raise Later(f"an unreadable answer from {path.split('?')[0]}") from None
        if body["retCode"] != 10006:  # too many visits
            break
        time.sleep(wait)
    if body["retCode"] != 0:
        raise Later(f"Bybit refused {path.split('?')[0]}: {body['retMsg']}")
    result: dict[str, Any] = body["result"]
    return result


# --- registered contracts -------------------------------------------------------------------


@dataclass(frozen=True)
class Contract:
    """One listing of a symbol. A relisted symbol is another contract."""

    symbol: str
    id: int
    launch_ms: int
    end_ms: int  # 0 while trading
    evidence: str  # "D98" or the notice that proves the end
    every: int  # hours between settlements when it was registered
    next: int  # next settlement hour seen then
    seen: int  # hour of that observation


def load_contracts(path: Path) -> list[Contract]:
    with path.open(encoding="utf-8", newline="") as stream:
        out = [
            Contract(
                symbol=r["symbol"],
                id=int(r["symbol_id"]),
                launch_ms=int(r["launch_ms"]),
                end_ms=int(r["end_ms"]),
                evidence=r["evidence"],
                every=int(r["every"]),
                next=int(r["next"]),
                seen=int(r["seen"]),
            )
            for r in csv.DictReader(stream)
        ]
    if len({c.symbol for c in out}) != len(out) or any(c.end_ms and not c.evidence for c in out):
        raise SystemExit(f"{path} repeats a symbol or has an end without evidence")
    return out


def matches(contract: Contract, record: Mapping[str, Any]) -> bool:
    """A listing is its number and its launch time together; either may be used again."""
    return (int(record["symbolId"]), int(record["launchTime"])) == (contract.id, contract.launch_ms)


def pool_hash(contracts: Iterable[Contract]) -> str:
    """The registered listings. A corrected end or pace does not change it."""
    lines = sorted(f"{c.symbol},{c.id},{c.launch_ms}" for c in contracts)
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()


# --- delisting notices ----------------------------------------------------------------------

WHEN = re.compile(r"([A-Z][a-z]{2})[a-z]* (\d{1,2}), (\d{4}),? (\d{1,2})(?::(\d\d))? ?([AP]M) ?UTC")
MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


def moments(text: str) -> set[int]:
    """Every UTC time written the way Bybit writes them."""
    out = set()
    for month, day, year, hour, minute, half in WHEN.findall(" ".join(text.split())):
        if month in MONTHS:
            at = datetime(
                int(year),
                MONTHS.index(month) + 1,
                int(day),
                int(hour) % 12 + 12 * (half == "PM"),
                int(minute or 0),
                tzinfo=UTC,
            )
            out.add(int(at.timestamp()) * 1000)
    return out


def names(notice: Mapping[str, Any], symbol: str) -> bool:
    """A notice about this USDT perpetual. Spot, margin and inverse notices are other products."""
    title = " ".join(f"{notice['title']} {notice['description']}".split())
    product = "perpetual contract" in title.lower() and "inverse" not in title.lower()
    return product and bool(re.search(rf"(?<![A-Z0-9]){symbol}(?![A-Z0-9])", title))


def published(notice: Mapping[str, Any]) -> int:
    return int(notice.get("publishTime") or notice["dateTimestamp"])


# --- store ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Identity:
    """The record a file belongs to. Files of different records never run together."""

    mode: str  # "registered" or "trial"
    campaign: str  # the merge commit that brought the tool, empty in a trial
    start: int
    pool: str
    key: str  # drawn once for every folder


class File:
    """A SQLite file that carries its identity and its role in the folder."""

    def __init__(self, path: Path | str, role: str, schema: str) -> None:
        self.db, self.role = sqlite3.connect(path), role
        self.db.executescript(
            schema + "create table if not exists identity(id int primary key, role text,"
            " mode text, campaign text, start int, pool text, key text);"
        )

    @property
    def identity(self) -> Identity | None:
        row = self.db.execute("select * from identity").fetchone()
        if row and row[1] != self.role:
            raise SystemExit(f"a {row[1]} file stands in the place of the {self.role} file")
        return Identity(*row[2:]) if row else None

    def bind(self, identity: Identity) -> None:
        with self.db:
            row = (0, self.role, *astuple(identity))
            self.db.execute("insert into identity values(?, ?, ?, ?, ?, ?, ?)", row)

    def used(self) -> bool:
        tables = self.db.execute("select name from sqlite_master where type = 'table'").fetchall()
        return any(self.db.execute(f"select 1 from {t} limit 1").fetchone() for (t,) in tables)


class Store(File):
    """Everything received, only ever added. A different value for a known key is a Hold."""

    def __init__(self, path: Path | str) -> None:
        super().__init__(path, "inputs", SCHEMA)
        self._read: tuple[int, list[tuple[str, dict[str, Any]]]] = (-1, [])

    def add(self, table: str, keys: int, rows: Iterable[Sequence[Any]]) -> None:
        """Add rows whose first `keys` columns are the key."""
        with self.db:
            columns = [r[1] for r in self.db.execute(f"pragma table_info({table})")]
            where = " and ".join(f"{c} = ?" for c in columns[:keys])
            marks = ", ".join("?" * len(columns))
            for row in rows:
                new = self.db.execute(f"insert or ignore into {table} values({marks})", tuple(row))
                if not new.rowcount:
                    old = self.db.execute(f"select * from {table} where {where}", row[:keys])
                    if tuple(old.fetchone()) != tuple(row):
                        raise rules.Hold(f"{table} already has another value for {row[:keys]}")

    def one(self, query: str, *values: Any) -> Any:
        return self.db.execute(query, values).fetchone()

    def document(self, kind: str, url: str, published: int, fetched: int, body: bytes) -> str:
        sha = hashlib.sha256(body).hexdigest()
        with self.db:
            self.db.execute(
                "insert or ignore into documents values(?, ?, ?, ?, ?, ?)",
                (sha, kind, url, published, fetched, body),
            )
        return sha

    def notices(self) -> list[tuple[str, dict[str, Any]]]:
        """Oldest first; of two versions published at the same moment the later one received."""
        count = self.one("select count(*) from documents")[0]
        if count != self._read[0]:
            rows = self.db.execute(
                "select sha, body from documents where kind = 'notice'"
                " order by published, fetched, rowid"
            )
            self._read = count, [(sha, json.loads(body)) for sha, body in rows]
        return self._read[1]

    def bars(self, symbol: str, first: int, stop: int) -> Any:
        """(stop - first, 5) values, NaN where nothing is stored."""
        out = np.full((stop - first, 5), np.nan)
        rows = self.db.execute(
            "select hour, open, high, low, close, turnover from bars"
            " where symbol = ? and hour >= ? and hour < ?",
            (symbol, first, stop),
        ).fetchall()
        if rows:
            table = np.array(rows, float)
            out[table[:, 0].astype(int) - first] = table[:, 1:]
        return out


# --- feed -----------------------------------------------------------------------------------


class Feed:
    """Fills the store and answers the questions of rules.Market from it."""

    def __init__(
        self,
        store: Store,
        contracts: Sequence[Contract],
        fetch: Callable[[str], bytes] = download,
        clock: Callable[[], int] = lambda: time.time_ns() // 1_000_000,
    ) -> None:
        self.store, self.fetch, self.clock = store, fetch, clock
        self.contracts = {c.symbol: c for c in contracts}
        self.hour = hour_of(clock())
        self.live: dict[tuple[str, int], Bar] = {}  # the bar that is still open, never stored
        self.listed: tuple[int, dict[str, list[dict[str, Any]]]] = (-1, {})  # of one hour
        self.proven: dict[str, tuple[int, int]] = {}  # hours whose settlement is not in doubt
        store.add(
            "schedule", 2, [(c.symbol, c.seen, c.next, c.every) for c in contracts if not c.end_ms]
        )

    def begin(self) -> None:
        """One pass over the data sees one hour, however long it takes."""
        self.hour, self.live = hour_of(self.clock()), {}

    def now(self) -> int:
        return self.hour

    def ask(self, path: str) -> dict[str, Any]:
        return ask(path, self.fetch)

    # what is known about a contract's life

    def end(self, symbol: str) -> int | None:
        """First hour without trading, only where the end is proven."""
        registered = self.contracts[symbol].end_ms
        row = self.store.one("select end_ms from ends where symbol = ?", symbol)
        ended = registered or (row[0] if row else 0)
        return end_hour(ended) if ended else None

    def excluded(self, hour: int) -> dict[str, str]:
        """Contracts whose record proves that they did not trade the 720 hours before `hour`."""
        out = {}
        for symbol, contract in self.contracts.items():
            end = self.end(symbol)
            if end is not None and end < hour:
                out[symbol] = f"ended {stamp(end)}"
            elif hour_of(contract.launch_ms) > hour - rules.WINDOW:
                out[symbol] = f"listed {stamp(hour_of(contract.launch_ms))}"
        return out

    # which listing trades under a symbol now

    def read_listings(self) -> None:
        """Everything that trades, once an hour: a bar is stored in a later hour than its own,
        so a symbol that came back as another listing is seen before anything of it is kept."""
        if self.listed[0] == self.hour:
            return
        found: dict[str, list[dict[str, Any]]] = {}
        cursor = ""
        while True:
            answer = self.ask(f"market/instruments-info?category=linear&limit=1000&cursor={cursor}")
            for record in answer["list"]:
                found.setdefault(record["symbol"], []).append(record)
            cursor = answer["nextPageCursor"]
            if not cursor or not answer["list"]:
                break
        self.listed = self.hour, found

    def records(self, symbol: str) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = self.ask(
            f"market/instruments-info?category=linear&symbol={symbol}"
        )["list"]
        return found

    def listing(self, symbol: str) -> dict[str, Any]:
        """The exchange's record of the registered listing. Nothing else may be used for it."""
        self.read_listings()
        rows = self.listed[1].get(symbol)
        if not rows:  # the list omits contracts that ended
            rows = self.records(symbol)
            if rows:
                self.listed[1][symbol] = rows
        for record in rows:
            if matches(self.contracts[symbol], record):
                return record
        if rows:
            raise rules.Hold(f"{symbol} is another listing now")
        raise Later(f"the exchange has no record of {symbol}")

    # fetching

    def observe(self) -> None:
        """Once an hour: when every contract settles next. This is the proof against holes."""
        hour = self.now()
        if self.store.one("select 1 from schedule where hour = ? limit 1", hour):
            return
        rows, tickers = [], self.ask("market/tickers?category=linear")["list"]
        self.listed = -1, {}  # read after the prices, so that no newer listing can hide in them
        self.read_listings()
        for t in tickers:
            contract = self.contracts.get(t["symbol"])
            following, every = int(t["nextFundingTime"] or 0), t["fundingIntervalHour"]
            known = contract and any(
                matches(contract, r) for r in self.listed[1].get(contract.symbol, [])
            )
            if contract and known and not contract.end_ms and following and every:
                rows.append((t["symbol"], hour, hour_of(following), int(every)))
        if hour_of(self.clock()) == hour:  # otherwise the answer may belong to the next hour
            self.store.add("schedule", 2, rows)

    def bars(self, symbol: str, since: int, until: int | None = None) -> None:
        """Every closed bar from `since` on. The last one needs its successor to be final.

        With `until`, only the bars before it are wanted, and nothing is asked once they are kept.
        """
        now, end = self.now(), self.end(symbol)
        last_hour = now if until is None else min(now, until)
        stop = last_hour if end is None else min(last_hour, end)
        known = {
            r[0]
            for r in self.store.db.execute(
                "select hour from bars where symbol = ? and hour >= ?", (symbol, since)
            )
        }
        first = next((h for h in range(since, stop) if h not in known), stop)
        if first >= stop and (end is not None or until is not None):
            return
        if end is None:
            self.listing(symbol)
        found: dict[int, Bar] = {}
        for a in range(first, last_hour + 1, 1000):
            b = min(a + 1000, last_hour + 1)
            start, last = ORIGIN + a * HOUR_MS, ORIGIN + b * HOUR_MS - 1
            for row in self.ask(
                f"market/kline?category=linear&symbol={symbol}&interval=60"
                f"&start={start}&end={last}&limit=1000"
            )["list"]:
                hour = hour_of(int(row[0]))
                o, h, low, c = (float(x) for x in row[1:5])
                if int(row[0]) != ORIGIN + hour * HOUR_MS or not (
                    0 < low <= min(o, c) and max(o, c) <= h < float("inf")
                ):
                    raise rules.Hold(f"{symbol} has an invalid bar at {stamp(hour)}")
                found[hour] = (o, h, low, c, float(row[6]))
        if end is None:
            end = self.prove_end(symbol, found, last_hour)
        if end is not None:
            # a flat bar without trades can follow the end
            if any(h >= end and bar[4] for h, bar in found.items()):
                raise rules.Hold(f"{symbol} traded after its recorded end")
            found = {h: bar for h, bar in found.items() if h < end}
        final = []
        for hour, bar in sorted(found.items()):
            following = found.get(hour + 1)
            if hour >= now:
                self.live[symbol, hour] = bar
            elif following is None and hour + 1 != end:
                continue  # a hole or a late answer: not known to be final
            elif following is not None and following[0] != bar[3]:
                raise Later(f"{symbol} at {stamp(hour)} is not final")
            else:
                final.append((symbol, hour, *bar))
        self.store.add("bars", 2, final)

    def certain(self, symbol: str, hour: int) -> bool:
        """Whether the settlement of an hour is stored or proven absent."""
        try:
            self.funding(symbol, hour)
            return True
        except Later:
            contract = self.contracts[symbol]
            # Nobody watched before the registration: ask again where its pace expects one.
            return hour <= contract.seen and not (contract.every and hour % contract.every == 0)

    def doubtful(self, symbol: str, since: int, stop: int) -> list[int]:
        """Hours in [since, stop) to ask for again. Later rows do not hide an earlier hole."""
        begin, clear = self.proven.get(symbol, (since, since))
        if since < begin or since > clear:
            begin = clear = since
        out = [h for h in range(max(since, clear), stop) if not self.certain(symbol, h)]
        self.proven[symbol] = begin, out[0] if out else max(clear, stop)
        return out

    def settlements(self, symbol: str, since: int) -> None:
        end = self.end(symbol)
        stop = self.now() + 1 if end is None else min(self.now(), end) + 1
        if end is None:
            self.listing(symbol)
        last = self.store.one(
            "select max(hour) from funding where symbol = ? and hour >= ?", symbol, since
        )[0]
        recent = range(since if last is None else last, stop)
        asked, rows = since, []
        for a in sorted({*self.doubtful(symbol, since, stop), *recent}):
            if a < asked:
                continue
            asked = min(a + 100, stop)  # never more than 200 settlements
            begin, final = ORIGIN + a * HOUR_MS, ORIGIN + asked * HOUR_MS - 1
            for item in self.ask(
                f"market/funding/history?category=linear&symbol={symbol}"
                f"&startTime={begin}&endTime={final}&limit=200"
            )["list"]:
                at = int(item["fundingRateTimestamp"])
                if at % HOUR_MS:
                    raise rules.Hold(f"{symbol} settled at an unexpected time")
                rows.append((symbol, hour_of(at), float(item["fundingRate"])))
        self.store.add("funding", 2, rows)

    def refresh_notices(self) -> None:
        """Newest delisting notices, back to a page that is already known."""
        for page in range(1, 40):
            items = self.ask(
                f"announcements/index?locale=en-US&type=delistings&limit=50&page={page}"
            )["list"]
            before = self.store.one("select count(*) from documents")[0]
            for item in items:
                body = json.dumps(item, ensure_ascii=False, sort_keys=True).encode()
                self.store.document("notice", item["url"], published(item), self.clock(), body)
            if len(items) < 50 or self.store.one("select count(*) from documents")[0] == before:
                return

    def notice(self, symbol: str) -> tuple[str, dict[str, Any], int] | None:
        """The latest notice for this listing of the symbol and the one moment it names."""
        launched = self.contracts[symbol].launch_ms
        found = [
            (sha, n)
            for sha, n in self.store.notices()
            if names(n, symbol) and published(n) > launched
        ]
        if not found:
            return None
        sha, latest = found[-1]
        times = moments(f"{latest['title']} {latest['description']}")
        if len(times) != 1:
            raise rules.Hold(f"the notice about {symbol} does not name one moment")
        return sha, latest, times.pop()

    def prove_end(self, symbol: str, found: Mapping[int, Bar], last_hour: int) -> int | None:
        """The end of a contract: notice, contract record and last bar must agree.

        None means that no notice is in effect by `last_hour`. A notice in effect without the rest is a Hold.
        """
        notice = self.notice(symbol)
        if notice is None or notice[2] > self.clock() or end_hour(notice[2]) > last_hour:
            return None
        sha, item, moment = notice
        contract = self.contracts[symbol]
        record = next((r for r in self.records(symbol) if matches(contract, r)), None)
        if record is None or record["status"] != "Closed":
            raise Later(f"{symbol} should have ended {stamp(end_hour(moment))}, no closed record")
        if int(record["deliveryTime"]) != moment:
            raise rules.Hold(f"the notice and the record of {symbol} name different ends")
        end = end_hour(moment)
        if end - 1 not in found and not self.store.one(
            "select 1 from bars where symbol = ? and hour = ?", symbol, end - 1
        ):
            raise rules.Hold(f"the last bar of {symbol} is not at its end")
        try:
            page = self.store.document(
                "page", item["url"], published(item), self.clock(), self.fetch(item["url"])
            )
        except Later:
            page = ""  # the notice itself, from the exchange's own API, is kept
        # The closed record keeps the last pace: the only later observation there can be.
        if not self.store.one(
            "select 1 from schedule where symbol = ? and hour >= ?", symbol, end - 1
        ):
            every = int(record["fundingInterval"]) // 60
            self.store.add("schedule", 2, [(symbol, end, end, every)])
        self.store.add("ends", 1, [(symbol, moment, sha, page, self.clock())])
        return end

    def collect_week(self, monday: int) -> None:
        """All bars a Monday decision needs, once every listing is known to be the registered one."""
        for symbol in self.contracts:
            if self.end(symbol) is None:
                self.listing(symbol)
        out = self.excluded(monday)
        for symbol in self.contracts:
            if symbol not in out:
                self.bars(symbol, monday - rules.WINDOW, monday)

    def collect_limits(self, monday: int) -> None:
        """Order limits of a week. Only what is still missing is asked for; nothing is replaced."""
        kept = self.store.db.execute("select symbol from limits where week = ?", (monday,))
        wanted = set(self.contracts) - set(self.excluded(monday)) - {s for (s,) in kept}
        if not wanted:
            return
        self.read_listings()  # if this fails, no contract has to be tried
        rows, missing = [], []
        for symbol in sorted(wanted):
            try:
                listing = self.listing(symbol)
            except rules.Hold:
                missing.append(symbol)
                continue
            try:
                lot = listing["lotSizeFilter"]
                values = [lot["qtyStep"], lot["minOrderQty"], lot.get("minNotionalValue") or "5"]
                values.append(lot["maxMktOrderQty"])
                if not all(Decimal(v) > 0 for v in values):
                    raise ValueError
            except (KeyError, TypeError, ValueError, ArithmeticError):
                missing.append(symbol)
                self.listed[1].pop(symbol)  # ask for this one again, not only in the next hour
            else:
                rows.append((monday, symbol, *values, self.clock()))
        self.store.add("limits", 2, rows)
        if missing:
            raise Later(f"no order limits yet for {', '.join(missing[:5])} ({len(missing)})")

    # rules.Market

    def bar(self, symbol: str, hour: int) -> tuple[float, float, float, float] | None:
        end = self.end(symbol)
        if end is not None and hour >= end:
            return None
        row = self.store.one(
            "select open, high, low, close from bars where symbol = ? and hour = ?", symbol, hour
        )
        if row:
            return tuple(row)
        live = self.live.get((symbol, hour))
        return live[:4] if live and hour == self.now() else None

    def funding(self, symbol: str, hour: int) -> float | None:
        """The rate settled at `hour`. None needs proof that nothing settled then."""
        row = self.store.one("select rate from funding where symbol = ? and hour = ?", symbol, hour)
        if row:
            return float(row[0])
        end = self.end(symbol)
        if end is not None and hour >= end:
            return None  # nobody settles after the end
        before = self.store.one(
            "select next, every from schedule where symbol = ? and hour < ?"
            " order by hour desc limit 1",
            symbol,
            hour,
        )
        after = self.store.one(
            "select next, every from schedule where symbol = ? and hour >= ? order by hour limit 1",
            symbol,
            hour,
        )
        if before and before[0] > hour:
            return None
        if before and after and before[1] == after[1] and hour % before[1]:
            return None
        raise Later(f"no proof that {symbol} did not settle at {stamp(hour)}")

    def daily_turnover(self, symbol: str, hour: int) -> float:
        window = self.store.bars(symbol, hour - 1 - rules.WINDOW, hour - 1)[:, 4]
        if not np.isfinite(window).all():
            raise rules.Hold(f"{symbol} lacks turnover before {stamp(hour)}")
        return float(window.sum()) / (rules.WINDOW / 24)

    def delisted(self, symbol: str, hour: int) -> bool:
        end = self.end(symbol)
        return end is not None and end <= hour


# --- registration file ----------------------------------------------------------------------


def write_contracts(pool: Path, symbols: Sequence[str], out: Path, store: Store) -> None:
    """The current listing of every symbol, with the evidence for each end so far."""
    feed = Feed(store, [])
    feed.refresh_notices()
    known = {c["symbol"]: c for c in json.loads(pool.read_text("utf-8"))["body"]["contracts"]}
    seen = feed.now()
    tickers = {t["symbol"]: t for t in feed.ask("market/tickers?category=linear")["list"]}
    if hour_of(feed.clock()) != seen:
        raise SystemExit("the hour changed while reading; run it again")
    rows = []
    for symbol in symbols:
        records = feed.ask(f"market/instruments-info?category=linear&symbol={symbol}")["list"]
        if len(records) != 1:
            raise SystemExit(f"{symbol} has {len(records)} records")
        record, evidence, ended = records[0], "", 0
        launch = int(record["launchTime"])
        if record["status"] != "Trading":
            ended = int(record["deliveryTime"])
            if known[symbol]["delist"] == ended:
                evidence = "D98"
            else:
                feed.contracts[symbol] = Contract(
                    symbol, int(record["symbolId"]), launch, 0, "", 0, 0, 0
                )
                notice = feed.notice(symbol)
                if notice is None or notice[2] != ended:
                    raise SystemExit(f"no notice proves the end of {symbol}")
                evidence = notice[1]["url"]
        ticker = tickers.get(symbol, {}) if not ended else {}
        if not ended and not ticker:
            raise SystemExit(f"{symbol} trades but has no ticker")
        rows.append(
            {
                "symbol": symbol,
                "symbol_id": record["symbolId"],
                "launch_ms": launch,
                "end_ms": ended,
                "evidence": evidence,
                "every": ticker.get("fundingIntervalHour", 0),
                "next": hour_of(int(ticker["nextFundingTime"])) if ticker else 0,
                "seen": seen,
            }
        )
    with out.open("w", encoding="utf-8", newline="") as stream:
        table = csv.DictWriter(stream, rows[0].keys(), lineterminator="\n")
        table.writeheader()
        table.writerows(rows)
