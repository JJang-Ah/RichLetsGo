"""Frozen D114-common-v2 boundaries. Changing any value needs a new rule version first."""

import hashlib
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

RULE_ID = "D114-common-v2"
COMMON_HASH = "1ed626ffc39bbd3348a53141db09e1f08cbb20e1287dccd4938947affbb4175f"
RULE_FILES = (
    "docs/reports/D114-common-rules.md",
    "docs/tasks/M2-14-d114-weekly-intraday.md",
)
COMMON_COMMIT = "58436fbfefe5ca375628e82dbc45dddd852e3ef2"  # merge of the v2 documents (PR #120)
MINUTE = 60_000
FIVE = 5 * MINUTE
HOUR = 60 * MINUTE
DAY = 24 * HOUR
WEEK = 7 * DAY
MIN_TURNOVER = Decimal(5_000_000)
# Specification fields by response group; the risk table and the mark series are whole items.
SPEC = {
    "priceFilter": ("tickSize",),
    "lotSizeFilter": ("qtyStep", "minOrderQty", "minNotionalValue", "maxMktOrderQty"),
    "leverageFilter": ("minLeverage", "maxLeverage", "leverageStep"),
}
RISK_TIERS, MARK = "risk_tiers", "mark"
ITEMS = frozenset({*(name for names in SPEC.values() for name in names), RISK_TIERS, MARK})
SNAPSHOT_AT = 1_794_316_475_022  # response time of the preserved 2026-11-10 stock list
EMA_BARS = 120  # completed 60-minute bars needed before the first signal

type Span = tuple[int, int]  # [start, end) in UTC milliseconds


class InputError(ValueError):
    """The market's input is unproven or contradictory: verdict stays undecided, never patched."""


def epoch(text: str) -> int:
    return int(datetime.fromisoformat(text).replace(tzinfo=UTC).timestamp() * 1000)


# D104 sealed sessions plus the whole T0 day (M2-14 section 1).
SEAL: Span = (epoch("2026-09-01"), epoch("2026-11-12"))


# Bybit changes intervals by itself from here on and publishes no notice for each change.
AUTO_INTERVALS = epoch("2025-10-30T08:00")


@dataclass(frozen=True)
class Segment:
    """`data` bounds every request; `trade` is the evaluated part."""

    data: Span
    trade: Span


@dataclass(frozen=True)
class Market:
    name: str
    segments: tuple[Segment, ...]
    slots: int
    auto: Span = (0, 0)  # funding intervals changed without notices (M2-15 A15)

    def weeks(self) -> list[tuple[Segment, int]]:
        """Mondays 00:00 UTC, starting at or just before each evaluated segment."""
        result = []
        for segment in self.segments:
            first, end = segment.trade
            week = monday(first)
            while week < end:
                result.append((segment, week))
                week += WEEK
        return result

    def segment_of(self, start: int, end: int) -> Segment:
        """The single allowed window containing [start, end); crossing the seal is refused."""
        for segment in self.segments:
            if segment.data[0] <= start < end <= segment.data[1]:
                return segment
        raise ValueError(f"{self.name} range outside the allowed windows")


COIN = Market(
    "coin",
    (
        Segment(
            (epoch("2021-11-01"), epoch("2026-10-01")),
            (epoch("2022-01-01"), epoch("2026-10-01")),
        ),
    ),
    10,
    (AUTO_INTERVALS, epoch("2100-01-01")),
)
STOCK = Market(
    "stock",
    (
        Segment(
            (epoch("2026-04-21"), epoch("2026-09-01")),
            (epoch("2026-05-25"), epoch("2026-09-01")),
        ),
        Segment(
            (epoch("2026-11-12"), epoch("2026-12-22")),
            (epoch("2026-12-14"), epoch("2026-12-22")),
        ),
    ),
    20,
    (AUTO_INTERVALS, epoch("2026-08-07T16:00")),
)
MARKETS = {m.name: m for m in (COIN, STOCK)}


def monday(at: int) -> int:
    # 1970-01-05 was a Monday.
    return (at - 4 * DAY) // WEEK * WEEK + 4 * DAY


def ceil_to(at: int, step: int) -> int:
    return -(-at // step) * step


def merge(spans: list[Span]) -> list[Span]:
    result: list[Span] = []
    for start, end in sorted(s for s in spans if s[0] < s[1]):
        if result and start <= result[-1][1]:
            result[-1] = (result[-1][0], max(result[-1][1], end))
        else:
            result.append((start, end))
    return result


def common_hash(documents: dict[str, bytes]) -> str:
    if set(documents) != set(RULE_FILES):
        raise ValueError("both rule documents are required")
    lines = "".join(
        f"{hashlib.sha256(documents[name]).hexdigest()}  {name}\n" for name in RULE_FILES
    )
    return hashlib.sha256(lines.encode()).hexdigest()


def verify_rules(root: Path) -> str:
    """Hash the committed Git blobs, so Windows line endings cannot change the result."""
    blobs = {
        name: subprocess.check_output(["git", "-C", str(root), "cat-file", "blob", f"HEAD:{name}"])
        for name in RULE_FILES
    }
    if common_hash(blobs) != COMMON_HASH:
        raise ValueError(f"{RULE_ID} documents differ from the registered common hash")
    return COMMON_HASH
