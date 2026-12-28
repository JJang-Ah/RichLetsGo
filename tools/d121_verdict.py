"""D121's one verdict after 26 weeks, computed on a copy of the record (M2-22d).

The rules are in docs/tasks/M2-22b-forward-record.md section 5-1; how they are read is listed in
docs/tasks/M2-22d-verdict.md. Asks nothing of the network and never changes the record.

python tools/d121_verdict.py           # how far the record is and whether it can be recomputed
python tools/d121_verdict.py --judge   # once, after 2027-07-05 02:00 UTC
"""

import argparse
import hashlib
import json
import math
import os
import sqlite3
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")  # before NumPy, as the recorder does

import d120_record as rec
import d121_feed as feeds
import d121_record as record
import d121_rules as rules

TOOL = "tools/d121_verdict.py"
HOURS = record.JUDGED * record.WEEK
YEAR = 365.25 * 24
NEEDED = {"R": 13, "D": 4}  # weeks with a holding
MIN_RETURN, MAX_FALL = 0.15, 0.20
DUST = 1e-9  # of the strategy's money: what cancelled signals leave behind is not a holding
ROUNDING = 1e-12
ORDER = {"settled": 0, "traded": 1, "ended": 1}
Rows = dict[tuple[int, str], str]


class NotYet(Exception):
    """No verdict can be given now. Says where the record stands and why."""


# --- a copy of the record -------------------------------------------------------------------


def copied[T: feeds.File](path: Path, make: Callable[[str], T]) -> T:
    if not path.is_file():
        raise SystemExit(f"{path} does not exist")
    out = make(":memory:")
    source = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        source.backup(out.db)
    finally:
        source.close()
    return out


def snapshot(folder: Path) -> tuple[feeds.Store, record.Book]:
    """The ledger first: the inputs copied after it hold everything it rests on."""
    base = copied(folder / "base.sqlite", lambda p: record.Book(p, "base"))
    store = copied(folder / "inputs.sqlite", feeds.Store)
    identity = store.identity
    if identity is None or base.identity != identity:
        raise SystemExit("the ledger and the inputs do not belong to one record")
    if identity.mode != "registered":
        raise SystemExit("a trial is not judged")
    return store, base


def offline(url: str) -> bytes:
    raise feeds.Later("a copy asks nothing")


# --- the same calculation again -------------------------------------------------------------


def same(a: Any, b: Any) -> bool:
    """Equal names in equal order, numbers up to rounding."""
    if isinstance(a, Mapping) and isinstance(b, Mapping):
        return a.keys() == b.keys() and all(same(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(map(same, a, b))
    if isinstance(a, float) and isinstance(b, float):
        return math.isclose(a, b, rel_tol=ROUNDING, abs_tol=ROUNDING)
    return bool(a == b)


class Case:
    """The copied record between its first and its last judged boundary."""

    def __init__(
        self,
        store: feeds.Store,
        base: record.Book,
        contracts: Sequence[feeds.Contract],
        history: Mapping[str, Any],
        clock: Callable[[], int],
    ) -> None:
        identity = store.identity
        assert identity
        self.identity, self.store = identity, store
        self.first = identity.start + 1
        self.last = self.first + HOURS
        self.hour = feeds.hour_of(clock())  # the real one
        self.now = min(self.hour, self.last)  # the calculation goes no further than the end
        self.rows = self.read(base)
        self.settled = max((h for h, stage in self.rows if stage == "settled"), default=None)
        self.ended = next((h for h, stage in self.rows if stage == "ended"), None)
        fresh = record.Book(":memory:", "base"), record.Book(":memory:", "small")
        for book in fresh:
            book.bind(identity)
        moment = feeds.ORIGIN + self.now * feeds.HOUR_MS
        self.feed = feeds.Feed(store, contracts, offline, lambda: moment)
        self.runner = record.Runner(self.feed, history, *fresh)
        self.again: Rows = {}
        self.stopped = ""  # why the calculation could not go on

    def read(self, book: record.Book) -> Rows:
        """Every step up to the last settlement. What the record does after it is not read."""
        found = book.db.execute("select hour, stage, body from hours where hour <= ?", (self.last,))
        rows = {(h, stage): body for h, stage, body in found}
        kept = [k for k in rows if k[0] < self.last or k[1] == "settled"]
        return {k: rows[k] for k in sorted(kept, key=lambda k: (k[0], ORDER[k[1]]))}

    def row(self, hour: int, stage: str) -> dict[str, Any]:
        body: dict[str, Any] = json.loads(self.rows[hour, stage])
        return body

    def recompute(self) -> None:
        """From the kept prices alone. Raises NotYet where the record says something else."""
        try:
            self.runner.advance("base")
        except rules.Hold as hold:
            self.stopped = str(hold)
        self.again = self.read(self.runner.books["base"][0])
        for (hour, stage), body in self.again.items():
            kept = self.rows.get((hour, stage))
            if kept is None and (self.settled is None or hour >= self.settled):
                break  # the record itself has not come this far
            if kept != body:
                raise NotYet(f"{stage} at {feeds.stamp(hour)} came out differently")
        reached = max((h for h, _ in self.again), default=self.first)
        self.decisions(reached)

    def decisions(self, reached: int) -> None:
        """The weekly decisions and D120's weights behind every trade before an hour."""
        confidence = self.runner.confidence
        try:
            stop = self.ended or reached - 1  # a shortage ends the hour after its decision
            for monday in range(self.identity.start, stop, record.WEEK):
                try:
                    again = record.decide(self.feed, monday, confidence.closes(monday))
                except record.Shortage as short:
                    again = {"hour": monday, "shortage": str(short)}
                kept = self.store.one("select body from weeks where hour = ?", monday)
                if kept is None or not same(again, json.loads(kept[0])):
                    raise NotYet(f"the decision of {feeds.stamp(monday)} came out differently")
            if reached <= self.first:
                return
            for i, weights in enumerate(confidence.weights(reached - 1).tolist()):
                hour = self.identity.start + i
                kept = self.store.one("select body from base where hour = ?", hour)
                if kept is None or not same(weights, json.loads(kept[0])):
                    raise NotYet(f"D120 weights of {feeds.stamp(hour)} came out differently")
        except rules.Hold as hold:
            raise NotYet(f"the decisions cannot be computed again: {hold}") from None

    def held(self) -> dict[str, list[int]]:
        """Weeks, from 1, in which each strategy held something for one confirmed hour."""
        out: dict[str, list[int]] = {name: [] for name in NEEDED}
        for hour, stage in self.rows:
            if stage != "traded" or (hour + 1, "settled") not in self.rows:
                continue
            week = (hour - self.first) // record.WEEK + 1
            for name, ledger in self.row(hour, stage)["ledgers"].items():
                if week not in out[name] and any(
                    abs(q) * rules.valid_bar(self.feed, s, hour)[0] >= DUST * ledger["equity"]
                    for s, q in ledger["quantity"].items()
                ):
                    out[name].append(week)
        return out


# --- progress and verdict -------------------------------------------------------------------


def progress(case: Case) -> dict[str, Any]:
    """Everything but the results: those are looked at once, by the verdict."""
    out: dict[str, Any] = {
        "from": feeds.stamp(case.first),
        "to": feeds.stamp(case.last),
        "settled": feeds.stamp(case.settled) if case.settled else None,
        "hours": case.settled - case.first if case.settled else 0,
        "of": HOURS,
        "held weeks": {},
        "recomputed": "nothing to compute yet",
        "problem": None,
    }
    if not case.settled:
        return out
    try:
        case.recompute()
        out["held weeks"] = {k: len(v) for k, v in case.held().items()}
        reached = max(h for h, stage in case.again if stage == "settled")
        out["recomputed"] = f"equal up to {feeds.stamp(min(reached, case.settled))}"
        # The open hour's price is not kept yet, so one hour less is as far as it can go.
        if case.ended is None and min(reached, case.settled) < case.now - 1:
            out["problem"] = case.stopped or "the record has not caught up"
    except (NotYet, rules.Hold) as problem:
        out["recomputed"], out["problem"] = "no", str(problem)
    return out


def verdict(case: Case) -> dict[str, Any]:
    """PASS, FAIL or UNDECIDED with its grounds, the same every time it is computed."""
    if case.ended is None and case.settled != case.last:
        at = feeds.stamp(case.settled) if case.settled else "not started"
        needed = feeds.stamp(case.last)
        raise NotYet(f"settled: {at}, needed: {needed}. Run without --judge to see what is wrong")
    if case.ended is None and case.hour <= case.last:  # also when nothing is held to be closed
        raise NotYet(f"the last hour is open until {feeds.stamp(case.last + 1)}")
    case.recompute()
    if case.again != case.rows:
        raise NotYet(f"the record cannot be computed to its end: {case.stopped}")
    digest = hashlib.sha256()
    for (hour, stage), body in case.rows.items():
        digest.update(f"{hour} {stage} {body}\n".encode())
    out: dict[str, Any] = {
        "campaign": case.identity.campaign,
        "from": feeds.stamp(case.first),
        "to": feeds.stamp(case.last),
        "record_sha256": digest.hexdigest(),
    }
    if case.ended is not None:
        monday = (case.ended - 1) // record.WEEK * record.WEEK
        week = json.loads(case.store.one("select body from weeks where hour = ?", monday)[0])
        reason = f"ended at {feeds.stamp(case.ended)}: {week['shortage']}"
        return out | {"verdict": "UNDECIDED", "reasons": [reason]}
    complete(case)
    try:
        held = case.held()
    except rules.Hold as hold:
        raise NotYet(str(hold)) from None
    out["held_weeks"] = held
    few = [
        f"{k} held in {len(held[k])} weeks of {n}" for k, n in NEEDED.items() if len(held[k]) < n
    ]
    if few:
        return out | {"verdict": "UNDECIDED", "reasons": few}
    account = rules.Account.load(case.row(case.last, "settled")["account"])
    before = account.equity
    try:
        after = account.close(case.feed)
    except rules.Hold as hold:
        raise NotYet(f"the copy cannot be closed yet: {hold}") from None
    yearly, fall = after ** (YEAR / HOURS) - 1, account.drawdown.deepest
    reasons = []
    if not yearly >= MIN_RETURN:
        reasons.append(f"yearly return {yearly:.6%} is below {MIN_RETURN:.0%}")
    if not fall <= MAX_FALL:
        reasons.append(f"largest fall {fall:.6%} is above {MAX_FALL:.0%}")
    return out | {
        "equity": before,
        "equity_closed": after,
        "yearly_return": yearly,
        "largest_fall": fall,
        "verdict": "FAIL" if reasons else "PASS",
        "reasons": reasons,
    }


def complete(case: Case) -> None:
    """Every settlement, every trade and the 27 kept accounts."""
    wanted = {(h, "settled") for h in range(case.first, case.last + 1)}
    wanted |= {(h, "traded") for h in range(case.first, case.last)}
    if case.rows.keys() != wanted:
        raise NotYet(f"{len(wanted ^ case.rows.keys())} steps are missing or unexpected")
    for hour in range(case.first, case.last + 1, record.WEEK):
        if "account" not in case.row(hour, "settled"):
            raise NotYet(f"no account was kept at {feeds.stamp(hour)}")


def keep(path: Path, result: Mapping[str, Any], about: Mapping[str, Any]) -> bool:
    """Write the verdict once. Later runs may only confirm it. True if it was written now."""
    if path.exists():
        if json.loads(path.read_text("utf-8"))["result"] != json.loads(json.dumps(result)):
            raise SystemExit(f"{path} holds another result; it was not changed")
        return False
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"result": result, "about": about}, indent=1), encoding="utf-8")
    tmp.rename(path)  # refuses on Windows if the file has appeared meanwhile
    return True


# --- command --------------------------------------------------------------------------------


def reviewed() -> str:
    """The merge that brought this version of the tool to origin/main."""
    found = record.merged("-1", "origin/main", "--", TOOL)
    if not found or record.git("diff", "--name-only", found[0], "--", TOOL):
        raise SystemExit("only the merged version of this tool may judge")
    return found[0]


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--folder", type=Path, default=record.ROOT / "data/d121-record")
    data = record.ROOT / "data/backtest/market_data"
    p.add_argument("--history", type=Path, default=data / "d120-history.npz")
    p.add_argument("--judge", action="store_true", help="write the one verdict")
    a = p.parse_args()
    tool = reviewed() if a.judge else ""
    store, base = snapshot(a.folder)
    versions = [r[0] for r in store.db.execute("select commit_sha from campaign order by id")]
    if not versions:
        raise SystemExit("the registration was interrupted")
    record.check_code(versions[-1])
    contracts, history = feeds.load_contracts(record.CONTRACTS), rec.load_history(a.history)
    case = Case(store, base, contracts, history, lambda: time.time_ns() // 1_000_000)
    if not a.judge:
        for name, value in progress(case).items():
            print(f"{name}: {value}")
        return
    try:
        result = verdict(case)
    except NotYet as reason:
        raise SystemExit(f"no verdict yet. {reason}") from None
    about = {"at": datetime.now(UTC).isoformat(), "tool": tool, "versions": versions}
    new = keep(a.folder / "verdict.json", result, about)
    print(json.dumps(result, indent=1))
    print("written" if new else "the same as the verdict already written")


if __name__ == "__main__":
    main()
