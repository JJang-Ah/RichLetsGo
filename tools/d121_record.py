"""D121 forward paper record: two ledgers fed by public prices (M2-22b). Places no orders.

The rules are in docs/tasks/M2-22b-forward-record.md. Needs numpy, which is not a dependency of
the trader.

python tools/d121_record.py register      # once after the merge, fixes the start, empty folder
python tools/d121_record.py run --watch   # catch up, then stay current
"""

import argparse
import dataclasses
import json
import os
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from functools import partial
from pathlib import Path
from typing import Any

os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")  # before NumPy: it would hold about 350 MB

import d120_record as rec
import d121_feed as feeds
import d121_rules as rules
import d121_small as small
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
REPORTS = ROOT / "docs/reports"
CONTRACTS = REPORTS / "D121-record/contracts.csv"
FROZEN = [
    *(f"tools/{n}.py" for n in ("d120_record", "d121_rules", "d121_small", "d121_feed")),
    "tools/d121_record.py",
    "docs/reports/D121-record/contracts.csv",
]
WEEK = 168
JUDGED = 26  # weeks from the first fill to the verdict
SMALL_CAPITAL = Decimal(250)
SHIFT = (feeds.ORIGIN - int(rec.ORIGIN.astype("datetime64[ms]").astype("int64"))) // feeds.HOUR_MS


class Shortage(rules.Hold):
    """Everything is proven and still fewer than ten contracts are eligible."""


def monday_after(ms: int) -> int:
    """The first Monday 00:00 UTC strictly after a moment. Hour 0 was a Monday."""
    return ((ms - feeds.ORIGIN) // (WEEK * feeds.HOUR_MS) + 1) * WEEK


# --- weekly decision ------------------------------------------------------------------------


def decide(feed: feeds.Feed, monday: int, btc: Any) -> dict[str, Any]:
    """Factor, ranking and relative strength targets, with what they rest on."""
    first, symbols = monday - rules.WINDOW, list(feed.contracts)
    out = feed.excluded(monday)
    window = {s: feed.store.bars(s, first, monday) for s in symbols}
    close = np.column_stack([window[s][:, 3] for s in symbols])
    turnover = np.column_stack([window[s][:, 4] for s in symbols])
    factor = rules.weekly_factor(btc)
    seen = np.isfinite(close).all(0)
    enough = np.where(seen, turnover, 0).sum(0) / (rules.WINDOW / 24) >= rules.MIN_TURNOVER
    out_mask = np.array([s in out for s in symbols])
    if (seen | out_mask).all() and (enough & ~out_mask).sum() < rules.TOP:
        raise Shortage(f"only {int((enough & ~out_mask).sum())} contracts are eligible")
    top = rules.rank(symbols, close, turnover, out_mask)
    names = [symbols[j] for j in top]
    daily = close[rules.WINDOW - 1 - 24 * rules.VOL_DAYS :: 24][:, top]
    return {
        "hour": monday,
        "factor": factor,
        "btc": {
            "volatility": rules.volatility(btc),
            "close": float(btc[-1]),
            "average": float(np.mean(btc)),
        },
        "top": names,
        "turnover": [float(turnover[:, j].sum()) / (rules.WINDOW / 24) for j in top],
        "weights": rules.strongest(names, daily, factor),
        "excluded": out,
    }


# --- D120 score -----------------------------------------------------------------------------


class Confidence:
    """D120's hourly weights from the frozen history and the stored bars of its four coins."""

    def __init__(self, feed: feeds.Feed, history: Mapping[str, Any], start: int) -> None:
        self.feed, self.history, self.start = feed, history, start
        self.first = len(history["c"]) - SHIFT  # first hour that the history does not have
        if start < self.first:
            raise SystemExit("the campaign starts inside the frozen history")

    def closes(self, monday: int) -> Any:
        """BTC's 90 daily closes before a Monday."""
        joined = np.r_[self.history["c"][:, 0], self._bars("BTCUSDT", monday)[:, 3]]
        return joined[: monday + SHIFT][23::24][-rules.TREND_DAYS :]

    def _bars(self, coin: str, stop: int) -> Any:
        bars = self.feed.store.bars(coin, self.first, stop)
        if not np.isfinite(bars).all():
            raise feeds.Later(f"{coin} lacks closed bars for the D120 score")
        return bars

    def _funding(self, coin: str, stop: int) -> Any:
        """Rates on the hour before their settlement, as D120 keeps them."""
        rates = dict(
            self.feed.store.db.execute(
                "select hour, rate from funding where symbol = ? and hour > ? and hour <= ?",
                (coin, self.first, stop),
            ).fetchall()
        )
        # Before the first observation D120's own check applies, afterwards the observed schedule.
        seen, every = self.feed.contracts[coin].seen, self.feed.contracts[coin].every
        observed = seen // 24 * 24
        old = [feeds.ORIGIN + h * feeds.HOUR_MS for h in rates if h <= observed]
        begin, end = (feeds.ORIGIN + h * feeds.HOUR_MS for h in (self.first, observed))
        try:
            rec.check_settlements(coin, old, begin, end)
        except SystemExit as problem:
            raise rules.Hold(str(problem)) from None
        out = np.zeros(stop - self.first)
        for hour in range(self.first + 1, stop):
            rate = rates.get(hour)
            if rate is None and hour > seen:
                rate = self.feed.funding(coin, hour)
            elif rate is None and hour > observed and hour % every == 0:
                raise feeds.Later(f"{coin} lacks the settlement of {feeds.stamp(hour)}")
            out[hour - 1 - self.first] = rate or 0.0
        return out  # the last hour's settlement is not used by any decision yet

    def weights(self, stop: int) -> Any:
        """Rows for the hours from the campaign start to before `stop`, all of them closed."""
        bars = [self._bars(c, stop) for c in rec.COINS]
        market = {
            k: np.r_[self.history[k], np.column_stack([b[:, i] for b in bars])]
            for i, k in enumerate("ohlc")
        }
        funding = np.column_stack([self._funding(c, stop) for c in rec.COINS])
        market["f"] = np.r_[self.history["f"], funding]
        n, begin = len(market["c"]), self.start + SHIFT
        # Whole days for the shape only; no decision or training target reads the added hours.
        padded = {k: np.pad(v, ((0, -n % 24), (0, 0)), mode="edge") for k, v in market.items()}
        day = str(rec.ORIGIN + np.timedelta64(begin // 24, "D"))
        hours, points, direction = rec.score(
            padded | {"live": self.history["live"]}, rec.quarters(day, n)
        )
        plan, limit = next(iter(rec.PLANS.values()))
        chosen = rec.recorded(hours[hours < n], begin)
        rows = rec.exposures(chosen, points, direction, plan, limit)[begin:n]
        last = int(chosen[-1])
        self.latest = {
            "hour": last + 1 - SHIFT,
            "scores": dict(zip(rec.COINS, points[last].tolist(), strict=True)),
            "sides": dict(zip(rec.COINS, direction[last].tolist(), strict=True)),
        }
        return rows

    def update(self, stop: int) -> None:
        """Keep the weights of every closed hour. A row that comes out differently is a Hold."""
        db = self.feed.store.db
        done = db.execute("select max(hour) from base").fetchone()[0]
        if done is not None and done >= stop - 1 and hasattr(self, "latest"):
            return
        rows = self.weights(stop)
        kept = {h: json.loads(b) for h, b in db.execute("select hour, body from base")}
        for i, row in enumerate(rows.tolist()):
            old = kept.get(self.start + i)
            if old is not None and np.abs(np.subtract(old, row)).max() > 1e-12:
                raise rules.Hold(f"D120 weights of {feeds.stamp(self.start + i)} came out changed")
        new = [(self.start + i, json.dumps(r)) for i, r in enumerate(rows.tolist())]
        self.feed.store.add("base", 1, [r for r in new if r[0] not in kept])


# --- ledgers --------------------------------------------------------------------------------


class Book(feeds.File):
    """One ledger in its own file. State and hourly row change together or not at all."""

    def __init__(self, path: Path | str, role: str) -> None:
        super().__init__(
            path,
            role,
            "create table if not exists state(id int primary key, body text);"
            "create table if not exists hours(hour int, stage text, body text,"
            " primary key(hour, stage)) without rowid;",
        )

    def load(self) -> dict[str, Any] | None:
        row = self.db.execute("select body from state").fetchone()
        return json.loads(row[0]) if row else None

    def save(self, state: Mapping[str, Any], row: Mapping[str, Any]) -> None:
        if state["stage"] == "settled" and state["hour"] % WEEK == 1:
            row = {**row, "account": state["account"]}  # a verdict closes a copy of this
        with self.db:
            self.db.execute(
                "insert into hours values(?, ?, ?)",
                (state["hour"], state["stage"], json.dumps(row)),
            )
            self.db.execute("insert or replace into state values(0, ?)", (json.dumps(state),))

    def weekly(self) -> list[tuple[str, float]]:
        """Equity at every Monday 01:00 boundary."""
        rows = self.db.execute(
            "select hour, body from hours where stage = 'settled' and hour % 168 = 1 order by hour"
        )
        return [(feeds.stamp(h), json.loads(b)["equity"]) for h, b in rows]


class BaseLedger:
    """Capital 1. The numbers that will be judged."""

    capital = 1.0

    def __init__(self, feed: feeds.Feed) -> None:
        self.feed = feed

    def start(self, hour: int) -> Any:
        return rules.Account.start(hour)

    def load(self, state: Mapping[str, Any]) -> Any:
        return rules.Account.load(state)

    def trade(self, account: Any, strength: Any, confidence: Any) -> dict[str, Any]:
        account.trade(self.feed, strength, confidence)
        return {}

    def worth(self, account: Any, hour: int) -> float:
        """Value at the latest price of the open hour, after trading at its open."""
        total = account.equity
        for ledger in (account.strength, account.confidence):
            for symbol, quantity in ledger.quantity.items():
                o, _, _, c = rules.valid_bar(self.feed, symbol, hour)
                total += quantity * (c - o)
        return float(total)

    def row(self, account: Any) -> dict[str, Any]:
        both = {"R": account.strength, "D": account.confidence}
        return {
            "equity": account.equity,
            "drawdown": account.drawdown.deepest,
            "ledgers": {
                k: {
                    "equity": x.equity,
                    "fees": x.fees,
                    "funding": x.funding,
                    "traded": x.traded,
                    "quantity": x.quantity,
                }
                for k, x in both.items()
            },
        }


class SmallLedger:
    """250 USDT under real order limits. Reference only."""

    capital = float(SMALL_CAPITAL)

    def __init__(self, feed: feeds.Feed) -> None:
        self.feed = feed

    def start(self, hour: int) -> Any:
        return small.SmallAccount.start(SMALL_CAPITAL, hour)

    def load(self, state: Mapping[str, Any]) -> Any:
        return small.SmallAccount.load(state)

    def specs(self, hour: int) -> dict[str, small.Spec]:
        rows = self.feed.store.db.execute(
            "select symbol, step, minimum, notional, largest from limits where week = ?",
            ((hour - 1) // WEEK * WEEK,),
        )
        return {r[0]: small.Spec(*(Decimal(x) for x in r[1:])) for r in rows}

    def trade(self, account: Any, strength: Any, confidence: Any) -> dict[str, Any]:
        exchange = small.Exchange(self.specs(account.hour))
        exchange.position = account.net()
        skips = account.trade(self.feed, exchange, {"R": strength, "D": confidence})
        return {
            "exposure": account.exposure(self.feed),
            "skipped": [
                {
                    "strategy": s.strategy,
                    "symbol": s.symbol,
                    "kind": s.kind,
                    "reason": s.reason,
                    "amount": float(s.amount),
                }
                for s in skips
            ],
        }

    def worth(self, account: Any, hour: int) -> float:
        total = float(account.equity)
        for symbol, quantity in account.net().items():
            o, _, _, c = rules.valid_bar(self.feed, symbol, hour)
            total += float(quantity) * (c - o)
        return total

    def row(self, account: Any) -> dict[str, Any]:
        return {
            "equity": float(account.equity),
            "drawdown": account.drawdown.deepest,
            "ledgers": {
                k: {
                    "equity": float(b.equity),
                    "fees": float(b.fees),
                    "funding": float(b.funding),
                    "traded": float(b.traded),
                    "quantity": {s: float(q) for s, q in b.quantity.items()},
                }
                for k, b in account.books.items()
            },
        }


# --- which record the files belong to -------------------------------------------------------


def connect(
    store: feeds.Store, books: Sequence[Book], wanted: feeds.Identity | None = None
) -> feeds.Identity:
    """The one identity of all three files. `wanted` is written only into an empty folder."""
    found = store.identity
    if found is None:
        if wanted is None:
            raise SystemExit("not registered yet")
        used = [f.role for f in (store, *books) if f.used()]
        if used:
            raise SystemExit(f"this folder already has other records: {', '.join(used)}")
        store.bind(wanted)
        found = wanted
    if wanted and dataclasses.replace(wanted, key=found.key) != found:
        raise SystemExit(f"this folder holds a {found.mode} from {feeds.stamp(found.start)}")
    started = store.one("select 1 from weeks") or store.one("select 1 from base")
    for book in books:
        if book.identity is None and wanted and not started and not book.used():
            book.bind(found)  # also finishes a registration that was interrupted
        if book.identity != found:
            raise SystemExit(f"the {book.role} ledger does not belong to this record")
    return found


# --- runner ---------------------------------------------------------------------------------


class Runner:
    def __init__(
        self,
        feed: feeds.Feed,
        history: Mapping[str, Any],
        base: Book,
        reference: Book,
    ) -> None:
        self.identity = connect(feed.store, (base, reference))
        if self.identity.pool != feeds.pool_hash(feed.contracts.values()):
            raise SystemExit("these are not the listings this record was started with")
        self.feed, self.start = feed, self.identity.start
        self.confidence = Confidence(feed, history, self.start)
        self.books: dict[str, tuple[Book, BaseLedger | SmallLedger]] = {
            "base": (base, BaseLedger(feed)),
            "small": (reference, SmallLedger(feed)),
        }
        self.problems: dict[str, tuple[str, int, bool]] = {}  # reason, since, only late

    def week(self, hour: int) -> dict[str, Any] | None:
        """The decision in force at `hour`: valid from Monday 01:00 to the next Monday 01:00."""
        row = self.feed.store.one(
            "select body from weeks where hour = ?", (hour - 1) // WEEK * WEEK
        )
        return json.loads(row[0]) if row else None

    def held(self) -> set[str]:
        out = set()
        for book, ledger in self.books.values():
            state = book.load()
            if state:
                row = ledger.row(ledger.load(state["account"]))
                out |= {s for x in row["ledgers"].values() for s in x["quantity"]}
        return out

    def oldest(self) -> int:
        """The boundary the slowest ledger stands on."""
        states = [book.load() for book, _ in self.books.values()]
        return min((s["hour"] for s in states if s), default=self.start + 1)

    # collecting

    def collect(self) -> None:
        """Prices of everything held or picked. One bad contract does not stop the others."""
        self.feed.observe()
        self.feed.refresh_notices()
        since, wanted = self.oldest(), self.held()
        for (body,) in self.feed.store.db.execute(
            "select body from weeks where hour >= ?", (since - WEEK,)
        ):
            wanted |= set(json.loads(body).get("weights", {}))
        warm, first = min(self.confidence.first, self.start - rules.WINDOW), self.confidence.first
        jobs = [(coin, warm, first) for coin in rec.COINS]
        jobs += [(s, since - 1, since) for s in sorted(wanted - set(rec.COINS))]
        failed = []
        for symbol, bars, settlements in jobs:
            try:
                self.feed.bars(symbol, bars)
                self.feed.settlements(symbol, settlements)
            except rules.Hold as hold:
                failed.append(hold)
        if self.feed.now() > self.start:
            self.confidence.update(self.feed.now())
        if failed:
            raise min(failed, key=lambda hold: isinstance(hold, feeds.Later))

    def plan(self) -> None:
        """Every Monday decision that is due. A Hold here leaves the holdings to `collect`."""
        store = self.feed.store
        for monday in range(self.start, self.feed.now() + 1, WEEK):
            if store.one("select 1 from weeks where hour = ?", monday):
                continue
            self.feed.collect_week(monday)
            try:
                week = decide(self.feed, monday, self.confidence.closes(monday))
            except Shortage as short:
                week = {"hour": monday, "shortage": str(short)}
            store.add("weeks", 1, [(monday, json.dumps(week))])
            self.collect()

    def limits(self) -> None:
        """Order limits of every decided week the small ledger still has to trade in."""
        state = self.books["small"][0].load()
        since = state["hour"] if state else self.start + 1
        for monday, body in self.feed.store.db.execute(
            "select hour, body from weeks where hour >= ? order by hour",
            ((since - 1) // WEEK * WEEK,),
        ).fetchall():
            if "shortage" not in json.loads(body):
                self.feed.collect_limits(monday)

    # advancing

    def targets(self, hour: int) -> tuple[dict[str, float] | None, dict[str, float]]:
        week = self.week(hour)
        if week is None:
            raise rules.Hold(f"the week of {feeds.stamp((hour - 1) // WEEK * WEEK)} is undecided")
        if "shortage" in week:
            raise Shortage(week["shortage"])
        row = self.feed.store.one("select body from base where hour = ?", hour - 1)
        if row is None:
            raise feeds.Later(f"no D120 weights yet for {feeds.stamp(hour)}")
        scaled = {c: w * week["factor"] for c, w in zip(rec.COINS, json.loads(row[0]), strict=True)}
        return (week["weights"] if hour == week["hour"] + 1 else None), scaled

    def advance(self, name: str) -> None:
        """Every step that is certain: settle at an open, trade once that hour has closed."""
        book, ledger = self.books[name]
        now = self.feed.now()
        state = book.load()
        if state is None:
            if now < self.start + 1:
                return
            account = ledger.start(self.start + 1)
            state = {"hour": self.start + 1, "stage": "settled", "account": account.dump()}
            book.save(state, ledger.row(account))
        while state["stage"] != "ended":
            account, hour = ledger.load(state["account"]), state["hour"]
            if state["stage"] == "settled":
                try:
                    goals = self.targets(hour)
                except Shortage as short:
                    state = {**state, "stage": "ended", "reason": str(short)}
                    book.save(state, ledger.row(account))
                    return
                if hour >= now:
                    return
                extra, stage = ledger.trade(account, *goals), "traded"
            else:
                if hour + 1 > now:
                    return
                hour, extra, stage = hour + 1, {}, "settled"
                account.settle(self.feed, hour)
            state = {"hour": hour, "stage": stage, "account": account.dump()}
            book.save(state, ledger.row(account) | extra)

    def tick(self) -> None:
        """Collect, decide, then move each ledger as far as the evidence reaches."""
        self.feed.begin()
        self.attempt("collect", self.collect)
        self.attempt("plan", self.plan)
        self.attempt("base", partial(self.advance, "base"))
        self.attempt("limits", self.limits)  # only the small ledger needs them
        self.attempt("small", partial(self.advance, "small"))

    def attempt(self, name: str, work: Callable[[], None]) -> None:
        try:
            work()
            self.problems.pop(name, None)
        except rules.Hold as hold:
            reason, late = str(hold), isinstance(hold, feeds.Later)
            old = self.problems.get(name)
            since = old[1] if old and old[0] == reason else self.feed.clock()
            self.problems[name] = (reason, since, late)

    # showing

    def view(self) -> dict[str, Any]:
        now = self.feed.now()
        out: dict[str, Any] = {
            "at": datetime.fromtimestamp(self.feed.clock() / 1000, UTC).isoformat(),
            "mode": self.identity.mode,
            "campaign": self.identity.campaign,
            "start": feeds.stamp(self.start),
            "verdict": feeds.stamp(self.start + 1 + JUDGED * WEEK),
            "hour": feeds.stamp(now),
            "week": self.week(now) if now > self.start else None,
            "score": getattr(self.confidence, "latest", None),
            "collecting": self.problem("collect"),
            "planning": self.problem("plan"),
            "limits": self.problem("limits"),
        }
        for name in self.books:
            out[name] = self.show(name, now)
        return out

    def problem(self, name: str) -> dict[str, Any] | None:
        if name not in self.problems:
            return None
        reason, since, late = self.problems[name]
        # A new hour takes a moment to appear, so a problem has to last before it counts.
        late = self.feed.clock() - since < (180 if late else 10) * 60_000
        at = datetime.fromtimestamp(since / 1000, UTC).isoformat()
        return {"reason": reason, "since": at, "late": late}

    def show(self, name: str, now: int) -> dict[str, Any]:
        book, ledger = self.books[name]
        state = book.load()
        problem = self.problem(name)
        if state is None:
            return {"status": "waiting", "problem": problem}
        behind = now - state["hour"]
        status = "running"
        if state["stage"] == "ended":
            status = "ended"
        elif problem or behind > 0:
            status = "late" if problem is None or problem["late"] else "held"
        account = ledger.load(state["account"])
        out = {
            "status": status,
            "problem": problem,
            "reason": state.get("reason"),
            "settled": feeds.stamp(state["hour"]),
            "behind": behind,
            "capital": ledger.capital,
            "confirmed": ledger.row(account),
            "weekly": book.weekly(),
            "open": None,
        }
        if status == "running":
            try:  # the same trade with the hour that is still open; never saved
                extra = ledger.trade(account, *self.targets(state["hour"]))
                worth = ledger.worth(account, now)
                out["open"] = ledger.row(account) | extra | {"worth": worth}
            except rules.Hold as hold:
                out["problem"] = {"reason": str(hold), "since": None, "late": True}
        return out


def publish(path: Path, report: Mapping[str, Any]) -> None:
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(report, allow_nan=False, ensure_ascii=False), encoding="utf-8")
    for wait in (0.05, 0.1, 0.2, None):
        try:
            tmp.replace(path)
            return
        except PermissionError:  # Windows refuses while the dashboard is reading the file
            if wait is None:
                raise
            time.sleep(wait)


# --- registration ---------------------------------------------------------------------------


def git(*words: str) -> str:
    done = subprocess.run(["git", "-C", str(ROOT), *words], capture_output=True, text=True)
    if done.returncode:
        raise SystemExit(f"git {words[0]} failed: {done.stderr.strip()}")
    return done.stdout.strip()


def check_code(commit: str) -> None:
    changed = git("diff", "--name-only", commit, "--", *FROZEN)
    if changed:
        raise SystemExit(f"not the registered version: {', '.join(changed.split())}")


def merged(*words: str) -> list[str]:
    """Commits of origin/main itself, not of the branches merged into it, newest first."""
    log = ("log", "-s", "--first-parent", "--diff-merges=first-parent", "--format=%H")
    return git(*log, *words).split()


def register(store: feeds.Store, books: Sequence[Book]) -> int:
    """The merge that brought this tool to main fixes the start; nobody chooses it.

    The first time needs an empty folder. Run again after a merged correction: the new version is
    noted, and the first merge, the start and the listings stay.
    """
    log = merged("--diff-filter=A", "origin/main", "--", "tools/d121_record.py")
    if not log:
        raise SystemExit("this tool is not on origin/main yet")
    current = merged("-1", "origin/main", "--", *FROZEN)[0]
    check_code(current)
    first = log[-1]
    start = monday_after(int(git("show", "-s", "--format=%ct", first)) * 1000)
    pool = feeds.pool_hash(feeds.load_contracts(CONTRACTS))
    connect(store, books, feeds.Identity("registered", first, start, pool, uuid.uuid4().hex))
    if not store.one("select 1 from campaign where commit_sha = ?", current):
        count = store.one("select count(*) from campaign")[0]
        store.add("campaign", 1, [(count, current, start, time.time_ns() // 1_000_000)])
    return int(start)


# --- command --------------------------------------------------------------------------------


def main() -> None:
    data = ROOT / "data/backtest/market_data"
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("command", choices=["contracts", "register", "run"])
    p.add_argument("--history", type=Path, default=data / "d120-history.npz")
    p.add_argument("--folder", type=Path, help="data/d121-record unless this is a trial")
    p.add_argument("--watch", action="store_true")
    p.add_argument("--trial", metavar="MONDAY", help="unregistered test run in its own folder")
    a = p.parse_args()
    if a.command == "contracts":
        symbols = (REPORTS / "D121-exploration/symbols.txt").read_text("utf-8").split()
        CONTRACTS.parent.mkdir(exist_ok=True)
        feeds.write_contracts(
            REPORTS / "D98-pool.json", symbols, CONTRACTS, feeds.Store(":memory:")
        )
        return
    official = ROOT / "data/d121-record"
    folder = a.folder or official
    if a.trial and folder.resolve() == official.resolve():
        raise SystemExit("a trial needs its own --folder")
    folder.mkdir(parents=True, exist_ok=True)
    store = feeds.Store(folder / "inputs.sqlite")
    books = Book(folder / "base.sqlite", "base"), Book(folder / "small.sqlite", "small")
    if a.command == "register":
        print("first decision", feeds.stamp(register(store, books)))
        return
    contracts = feeds.load_contracts(CONTRACTS)
    if a.trial:
        start = feeds.hour_of(int(np.datetime64(a.trial, "ms").astype("int64")))
        if start % WEEK:
            raise SystemExit("a trial starts on a Monday")
        pool = feeds.pool_hash(contracts)
        connect(store, books, feeds.Identity("trial", "", start, pool, uuid.uuid4().hex))
    else:
        if connect(store, books).mode != "registered":
            raise SystemExit("this folder holds a trial")
        version = store.one("select commit_sha from campaign order by id desc limit 1")
        if not version:
            raise SystemExit("the registration was interrupted; run register again")
        check_code(version[0])
    runner = Runner(feeds.Feed(store, contracts), rec.load_history(a.history), *books)
    while True:
        runner.tick()
        view = runner.view()
        publish(folder / "d121-paper.json", view)
        for name in ("base", "small"):
            shown = view[name]
            print(view["at"][:19], name, shown["status"], shown.get("settled"), shown["problem"])
        for part in ("collecting", "planning", "limits"):
            if view[part]:
                print(view["at"][:19], part, view[part], file=sys.stderr)
        sys.stdout.flush()
        if not a.watch:
            return
        time.sleep(60)


if __name__ == "__main__":
    main()
