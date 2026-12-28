"""What the registered D121 recorder wants now, read without touching it (M2-22e, L1 and L8).

Reads the recorder's status and its input file and returns weights. No network, keys or orders.
The rules are in docs/tasks/M2-22e-interpretation.md. Hours count as in d121_rules.
"""

import json
import sqlite3
from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import d120_record as rec
import d121_feed as feeds
import numpy as np

WEEK = 168
SLOT = 4  # hours between D120 decisions
PARTS = rec.HOLD // SLOT  # decisions that overlap
FULL = float(max(next(iter(rec.PLANS.values()))[0]))  # largest size of one decision
NEAR = 1e-12  # the same allowance as the registered code
FRESH_MS = 180_000  # oldest status that may still be used


class Missing(Exception):
    """There is no target for this hour. `waiting` when the recorder is only still working."""

    def __init__(self, reason: str, waiting: bool = False) -> None:
        super().__init__(reason)
        self.waiting = waiting


@dataclass(frozen=True)
class Record:
    """The rows of the recorder's input file that one hour needs."""

    mode: str
    campaign: str
    start: int
    week: Mapping[str, Any] | None
    base: Mapping[int, Sequence[float]]


@dataclass(frozen=True)
class Targets:
    hour: int
    week: int  # the Monday whose decision is in force
    strength: Mapping[str, float]
    confidence: Mapping[str, float]


def week_of(hour: int) -> int:
    """A decision holds from Monday 01:00 to the next Monday 01:00."""
    return (hour - 1) // WEEK * WEEK


def connect(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=1)


def read_record(path: Path, hour: int) -> Record:
    """Read and close at once, so that the recorder is never kept from writing."""
    try:
        with closing(connect(path)) as db:
            who = db.execute("select mode, campaign, start from identity").fetchone()
            week = db.execute("select body from weeks where hour = ?", (week_of(hour),)).fetchone()
            base = db.execute("select hour, body from base where hour < ?", (hour + 1,)).fetchall()
    except sqlite3.Error as problem:
        raise Missing(f"the recorder's file cannot be read: {problem}") from None
    if who is None:
        raise Missing("the recorder's file has no identity")
    rows = {h: json.loads(b) for h, b in base}
    mode, campaign, start = who
    return Record(mode, campaign, start, json.loads(week[0]) if week else None, rows)


# --- the first day --------------------------------------------------------------------------


def confidence(record: Record, first: int, hour: int) -> list[float]:
    """D120 weights at `hour` for an account whose first decision is the one at `first`.

    The file keeps averages of six decisions. Everything before the campaign was zero, so the
    single decisions follow one after another, and the ones before `first` are left out.
    """
    start, last = record.start, hour - 1
    if not start <= first <= last or (first - start) % WEEK:
        raise Missing("this hour is before the first live decision")
    if [h for h in range(start, hour) if h not in record.base]:
        raise Missing("D120 weights are missing since the start of the campaign")
    kept = np.array([record.base[h] for h in range(start, hour)], float)
    if kept.shape != (hour - start, len(rec.COINS)) or not np.isfinite(kept).all():
        raise Missing("D120 weights are invalid")
    slots = kept[::SLOT]
    if np.abs(kept - np.repeat(slots, SLOT, axis=0)[: len(kept)]).max() > NEAR:
        raise Missing("D120 weights changed inside one decision")
    single = np.zeros_like(slots)
    for k in range(len(slots)):
        before = slots[k - 1] if k else 0.0
        single[k] = PARTS * (slots[k] - before) + (single[k - PARTS] if k >= PARTS else 0.0)
    if np.abs(single).sum(1).max() > FULL + NEAR:
        raise Missing("a D120 decision is larger than its plan allows")
    k, own = len(slots) - 1, (first - start) // SLOT
    since = max(own, k - PARTS + 1)
    built = single[since:].sum(0) / PARTS
    if k - PARTS + 1 < own and own:
        return [float(x) for x in built]
    if np.abs(built - slots[k]).max() > NEAR:
        raise Missing("the rebuilt D120 weights do not meet the recorded ones")
    return [float(x) for x in slots[k]]


# --- one hour -------------------------------------------------------------------------------


def read(status: Mapping[str, Any], record: Record, first: int, now: int) -> Targets:
    """The targets of the hour that `now` (UTC milliseconds) lies in, or Missing with a reason."""
    hour = feeds.hour_of(now)
    try:
        at = int(datetime.fromisoformat(status["at"]).timestamp() * 1000)
        who = status["mode"], status["campaign"], status["start"]
        shown, base = status["hour"], status["base"]
        state, problem, settled = base["status"], base["problem"], base.get("settled")
    except (KeyError, TypeError, ValueError):
        raise Missing("the recorder's status cannot be read") from None
    if who != (record.mode, record.campaign, feeds.stamp(record.start)):
        raise Missing("the status and the file belong to different records")
    if record.mode != "registered" or not record.campaign:
        raise Missing("this is not the registered record")
    if at > now:
        raise Missing("the recorder's status comes from the future")
    if now - at > FRESH_MS:
        raise Missing("the recorder's status is too old")
    if state == "ended" or state == "held" or (problem and not problem.get("late")):
        raise Missing(f"the recorder has stopped: {problem['reason'] if problem else state}")
    if shown != feeds.stamp(hour) or state != "running" or problem:
        raise Missing("the recorder is still working on this hour", waiting=True)
    if settled != feeds.stamp(hour):
        raise Missing("the base ledger has not reached this hour", waiting=True)
    if not record.base or max(record.base) != hour - 1:
        raise Missing("the last D120 row is not the hour that just closed", waiting=True)
    week = record.week
    if week is None:
        raise Missing("this week is not decided yet", waiting=True)
    if "shortage" in week:
        raise Missing(f"this week has no decision: {week['shortage']}")
    if week.get("hour") != week_of(hour):
        raise Missing("the weekly decision belongs to another week")
    factor = float(week["factor"])
    if not 0 < factor < float("inf"):
        raise Missing("the weekly factor is invalid")
    rows = confidence(record, first, hour)
    return Targets(
        hour,
        week_of(hour),
        dict(week["weights"]),
        {c: w * factor for c, w in zip(rec.COINS, rows, strict=True)},
    )


def lock_until(at: int) -> int:
    """The first Monday 01:00 UTC strictly after a moment."""
    first = feeds.ORIGIN + feeds.HOUR_MS
    week = WEEK * feeds.HOUR_MS
    return first + ((at - first) // week + 1) * week
