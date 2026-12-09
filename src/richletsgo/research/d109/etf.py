"""Parse and check frozen ETF daily bars (M2-12 2.2). No signals or P&L are computed here.

Primary source: Yahoo chart v8 `close` (raw; dividend-adjusted `adjclose` is a separate field).
Second source: CNBC bars with the `unadjusted` path. Both are read from frozen raw bytes.
"""

import json
import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

START, END = "2004-01-02", "2026-10-30"
TOLERANCE = 0.01  # |C2 - C1| / C1 > 0.01 stops the freeze (M2-12 2.2)


@dataclass(frozen=True)
class Bar:
    day: str  # ISO date of the XNYS session
    open: object
    high: object
    low: object
    close: object


@dataclass(frozen=True)
class YahooFile:
    bars: list[Bar]
    splits: list[dict[str, object]]  # split events reported anywhere in the response
    dividends: int  # number of dividend events reported (evidence only)
    adjusted_differs: bool  # adjclose != close on some row: `close` is not dividend-adjusted


def _number(value: object) -> object:
    """Keep the source value; convert decimal strings to float, leave junk for the checker."""
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return value
    return value


def _session_day(stamp: int) -> str:
    """Session date of a Yahoo daily stamp without a timezone database.

    Yahoo stamps daily bars at the 09:30 New York open (13:30 or 14:30 UTC), so the UTC
    calendar date is the New York date. Anything outside 10:00-23:59 UTC is refused.
    """
    moment = datetime.fromtimestamp(stamp, UTC)
    if not 10 <= moment.hour <= 23:
        raise ValueError(f"unexpected Yahoo stamp {stamp} ({moment.isoformat()})")
    return moment.date().isoformat()


def parse_yahoo(raw: bytes) -> YahooFile:
    result = json.loads(raw)["chart"]["result"][0]
    quote = result["indicators"]["quote"][0]
    adj = result["indicators"].get("adjclose", [{}])[0].get("adjclose") or []
    bars = []
    for i, stamp in enumerate(result.get("timestamp") or []):
        day = _session_day(stamp)
        bars.append(
            Bar(day, quote["open"][i], quote["high"][i], quote["low"][i], quote["close"][i])
        )
    events = result.get("events") or {}
    splits = sorted(
        (
            {
                "day": _session_day(int(e["date"])),
                "numerator": e.get("numerator"),
                "denominator": e.get("denominator"),
            }
            for e in (events.get("splits") or {}).values()
        ),
        key=lambda s: str(s["day"]),
    )
    differs = any(
        isinstance(a, float) and isinstance(b.close, float) and a != b.close
        for a, b in zip(adj, bars, strict=False)
    )
    return YahooFile(bars, splits, len(events.get("dividends") or {}), differs)


def parse_cnbc(raw: bytes) -> list[Bar]:
    data = json.loads(raw)
    if data["requestDetails"]["adjusted"] != "UNADJUSTED":
        raise ValueError("CNBC response is not the unadjusted series")
    bars = []
    for row in data["barData"]["priceBars"]:
        stamp = str(row["tradeTime"])
        day = f"{stamp[0:4]}-{stamp[4:6]}-{stamp[6:8]}"
        bars.append(
            Bar(
                day,
                _number(row["open"]),
                _number(row["high"]),
                _number(row["low"]),
                _number(row["close"]),
            )
        )
    return bars


def _valid(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value > 0
    )


@dataclass(frozen=True)
class Check:
    rejections: list[str]  # any entry stops the freeze
    missing: list[str]  # any entry makes stage 1 INDETERMINATE (frozen as-is)

    @property
    def ok(self) -> bool:
        return not self.rejections and not self.missing


def check(bars: Sequence[Bar], sessions: Iterable[str]) -> Check:
    """Apply the M2-12 2.2 rejection and missing-session rules to one symbol's bars."""
    wanted = list(sessions)
    allowed = set(wanted)
    rejections: list[str] = []
    seen: set[str] = set()
    for bar in bars:
        if bar.day in seen:
            rejections.append(f"{bar.day} duplicate")
        seen.add(bar.day)
        if bar.day not in allowed:
            rejections.append(f"{bar.day} not an XNYS session in range")
        fields = (bar.open, bar.high, bar.low, bar.close)
        if not all(_valid(v) for v in fields):
            rejections.append(f"{bar.day} non-numeric or non-positive value")
            continue
        o, h, lo, c = (float(v) for v in fields)  # type: ignore[arg-type]
        if lo > min(o, c) or h < max(o, c) or lo > h:
            rejections.append(f"{bar.day} inconsistent OHLC")
    missing = [d for d in wanted if d not in seen]
    return Check(rejections, missing)


@dataclass(frozen=True)
class Comparison:
    compared: int
    max_relative: float
    max_day: str | None
    over: list[str]  # days with |C2 - C1| / C1 > TOLERANCE
    only_primary: list[str]
    only_secondary: list[str]


def compare(primary: Sequence[Bar], secondary: Sequence[Bar]) -> Comparison:
    """Close-to-close check, primary close as the denominator (same split units)."""
    second = {b.day: b for b in secondary}
    first = {b.day: b for b in primary}
    worst, worst_day, over, n = 0.0, None, [], 0
    for day in sorted(first.keys() & second.keys()):
        c1, c2 = first[day].close, second[day].close
        if not (_valid(c1) and _valid(c2)):
            over.append(day)
            continue
        n += 1
        rel = abs(float(c2) - float(c1)) / float(c1)  # type: ignore[arg-type]
        if rel > worst:
            worst, worst_day = rel, day
        if rel > TOLERANCE:
            over.append(day)
    return Comparison(
        n,
        worst,
        worst_day,
        over,
        sorted(first.keys() - second.keys()),
        sorted(second.keys() - first.keys()),
    )


def in_range(bars: Sequence[Bar], start: str = START, end: str = END) -> list[Bar]:
    return [b for b in bars if start <= b.day <= end]


@dataclass(frozen=True)
class Override:
    """A user-approved single close replacement, decided before any signal was computed."""

    symbol: str
    day: str
    expected_primary: float  # the primary close must still be this value, or the override fails
    expected_secondary: float  # the approved replacement value; any other value fails
    approval: str


@dataclass(frozen=True)
class Exception_:
    """A recorded exception to the second-source rules for one symbol and day.

    kind "secondary_missing": the second source has no row; the primary row is used without
    a close cross-check. kind "secondary_rejected": the second-source row fails a rejection
    rule; its close is still compared. Anything not listed stops the freeze.
    """

    symbol: str
    day: str
    kind: str
    approval: str
    reason: str


def apply_override(
    primary: Sequence[Bar], secondary: Sequence[Bar], rule: Override
) -> tuple[list[Bar], dict[str, object]]:
    """Replace only the close of one primary bar with the second source's close."""
    firsts = [b for b in primary if b.day == rule.day]
    seconds = [b for b in secondary if b.day == rule.day]
    if len(firsts) != 1 or len(seconds) != 1:
        raise ValueError(f"override {rule}: need exactly one row per source on that day")
    if firsts[0].close != rule.expected_primary or seconds[0].close != rule.expected_secondary:
        raise ValueError(f"override {rule} no longer matches the raw data")
    new = seconds[0].close
    out, record = [], None
    for bar in primary:
        if bar.day != rule.day:
            out.append(bar)
            continue
        out.append(Bar(bar.day, bar.open, bar.high, bar.low, new))
        record = {
            "symbol": rule.symbol,
            "day": rule.day,
            "field": "close",
            "primary_close": bar.close,
            "secondary_close": new,
            "approval": rule.approval,
        }
    if record is None:
        raise ValueError(f"override day {rule.day} not in primary data")
    return out, record


def to_csv(bars: Sequence[Bar]) -> str:
    """Frozen judgment input: one row per session, float repr kept exactly as parsed."""
    lines = ["date,open,high,low,close"]
    lines += [f"{b.day},{b.open!r},{b.high!r},{b.low!r},{b.close!r}" for b in bars]
    return "\n".join(lines) + "\n"


def freeze_stops(
    symbol: str,
    primary: Check,
    secondary: Check,
    diff: Comparison,
    exceptions: Sequence[Exception_],
    secondary_bars: Sequence[Bar],
) -> list[str]:
    """Every reason this symbol must not be frozen (M2-12 2.2, PR #97 review).

    A "secondary_rejected" exception covers only the approved failure: exactly one second-source
    row that day, whose open is below its low, with no other violation. Duplicates always stop.
    """
    allowed_missing = {e.day for e in exceptions if e.kind == "secondary_missing"}
    allowed_rejected = {
        e.day
        for e in exceptions
        if e.kind == "secondary_rejected" and _only_open_below_low(secondary_bars, e.day)
    }
    stops = []
    if primary.rejections:
        stops.append(f"{symbol} primary rejected: {primary.rejections[:5]}")
    if primary.missing:
        stops.append(f"{symbol} primary missing sessions: {primary.missing[:5]}")
    if diff.over:
        stops.append(f"{symbol} close mismatch > 1%: {diff.over[:5]}")
    extra_missing = [d for d in secondary.missing if d not in allowed_missing]
    if extra_missing:
        stops.append(f"{symbol} second source missing without exception: {extra_missing[:5]}")
    bad = [
        r
        for r in secondary.rejections
        if r.split(" ", 1)[0] not in allowed_rejected or not r.endswith(" inconsistent OHLC")
    ]
    if bad:
        stops.append(f"{symbol} second source rejected without exception: {bad[:5]}")
    uncompared = [d for d in diff.only_primary if d not in allowed_missing]
    if uncompared or diff.only_secondary:
        stops.append(f"{symbol} closes not compared: {(uncompared + diff.only_secondary)[:5]}")
    unused = sorted(
        e.day
        for e in exceptions
        if (e.kind == "secondary_missing" and e.day not in secondary.missing)
        or (
            e.kind == "secondary_rejected"
            and (
                e.day not in allowed_rejected
                or [r for r in secondary.rejections if r.startswith(e.day + " ")]
                != [f"{e.day} inconsistent OHLC"]
            )
        )
    )
    if unused:
        stops.append(f"{symbol} exception no longer matches the data: {unused}")
    return stops


def _only_open_below_low(bars: Sequence[Bar], day: str) -> bool:
    rows = [b for b in bars if b.day == day]
    if len(rows) != 1:
        return False
    b = rows[0]
    if not all(_valid(v) for v in (b.open, b.high, b.low, b.close)):
        return False
    o, h, lo, c = (float(v) for v in (b.open, b.high, b.low, b.close))  # type: ignore[arg-type]
    return o < lo and lo <= c and lo <= h and h >= max(o, c)
