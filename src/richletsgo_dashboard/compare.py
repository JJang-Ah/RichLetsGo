"""D120 and D121 paper records side by side, read from the files their workers publish (M2-22c)."""

from collections.abc import Callable
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, Literal, NamedTuple, Self

from pydantic import AwareDatetime, BaseModel, Field, model_validator

from . import fmt, paper, research

HOUR, WEEK = timedelta(hours=1), timedelta(weeks=1)
D120_LATE = timedelta(seconds=150)
D121_LATE = timedelta(minutes=10)  # a Monday decision alone takes a few minutes
Positive = Annotated[Decimal, Field(gt=0, le=10**12)]
Amount = Annotated[Decimal, Field(ge=-(10**12), le=10**12)]
Share = Annotated[Decimal, Field(ge=0, le=1)]
STATUS = {
    "waiting": "시작 대기",
    "running": "진행 중",
    "late": "확정 지연",
    "held": "보류",
    "ended": "종료 · 미판정",
}
NAMES = {"base": "D121 기준", "small": "D121 250 USDT 참고"}
KINDS = {"enter": "진입", "add": "늘리기", "reduce": "줄이기", "exit": "청산", "flip": "방향 전환"}
REASONS = {"quantity": "최소 수량 미달", "notional": "최소 금액 미달"}


# --- what the D121 recorder publishes --------------------------------------------------------


class Problem(BaseModel):
    reason: str
    late: bool


class Part(BaseModel):
    """One strategy inside a ledger."""

    equity: Positive
    fees: Amount
    funding: Amount
    traded: Amount
    quantity: dict[str, Amount]


class Parts(BaseModel):
    R: Part
    D: Part


class Skip(BaseModel):
    strategy: str
    symbol: str
    kind: str
    reason: str
    amount: Amount

    @property
    def text(self) -> str:
        return f"{KINDS.get(self.kind, self.kind)} · {REASONS.get(self.reason, self.reason)}"


class State(BaseModel):
    equity: Positive
    drawdown: Share
    ledgers: Parts


class Open(State):
    """The hour that is still running: shown, never compared."""

    worth: Amount
    skipped: list[Skip] = []


class Ledger(BaseModel):
    status: Literal["waiting", "running", "late", "held", "ended"]
    problem: Problem | None
    reason: str | None = None
    settled: AwareDatetime | None = None
    behind: int = 0
    capital: Positive = Decimal(1)
    confirmed: State | None = None
    weekly: list[tuple[AwareDatetime, Positive]] = []
    open: Open | None = None

    @property
    def label(self) -> str:
        return STATUS[self.status]

    @property
    def total(self) -> Decimal | None:
        return self.confirmed.equity / self.capital - 1 if self.confirmed else None

    @property
    def provisional(self) -> Decimal | None:
        return self.open.worth / self.capital - 1 if self.open else None

    def points(self) -> dict[datetime, Decimal]:
        """Return since the start at every confirmed boundary the file still names."""
        out = {at: equity / self.capital - 1 for at, equity in self.weekly}
        if self.settled and self.total is not None:
            out[self.settled] = self.total
        return out

    def valid(self, first: datetime, hour: datetime) -> bool:
        if self.status == "waiting":
            return self.confirmed is None and self.settled is None and not self.weekly
        mondays = [at for at, _ in self.weekly]
        return (
            self.confirmed is not None
            and self.settled is not None
            and first <= self.settled <= hour
            and self.settled + self.behind * HOUR == hour
            and mondays == [first + i * WEEK for i in range(len(mondays))]
            and bool(mondays)
            and self.settled - WEEK < mondays[-1] <= self.settled
        )


class Bitcoin(BaseModel):
    volatility: Decimal = Field(ge=0, le=100)
    close: Positive
    average: Positive


class Week(BaseModel):
    """The decision in force: either a reason why there is none, or all that the page shows."""

    hour: int
    shortage: str | None = Field(None, min_length=1)
    factor: Decimal | None = Field(None, ge=0, le=2)
    btc: Bitcoin | None = None
    top: list[str] = Field([], max_length=10)
    weights: dict[str, Annotated[Decimal, Field(ge=0, le=3)]] = {}
    excluded: dict[str, str] = {}

    @model_validator(mode="after")
    def complete(self) -> Self:
        if self.shortage is None and (
            self.factor is None
            or self.btc is None
            or len(set(self.top)) != 10
            or not set(self.weights) <= set(self.top)
        ):
            raise ValueError("neither a shortage nor a complete decision")
        return self


class Record(BaseModel):
    at: AwareDatetime
    mode: Literal["registered", "trial"]
    campaign: str  # the merge commit; the recorder leaves it empty in a trial
    start: AwareDatetime
    verdict: AwareDatetime
    hour: AwareDatetime
    week: Week | None
    collecting: Problem | None
    planning: Problem | None
    limits: Problem | None
    base: Ledger
    small: Ledger

    @property
    def first(self) -> datetime:
        """The boundary of the first fill: both ledgers stand at their capital."""
        return self.start + HOUR

    def valid(self, now: datetime) -> bool:
        return (
            self.at <= now + timedelta(seconds=5)
            and self.hour <= self.at
            and bool(self.campaign or self.mode == "trial")
            and 2020 < self.start.year < 2100
            and self.start.weekday() == 0
            and self.verdict == self.first + 26 * WEEK
            and all(x.valid(self.first, self.hour) for x in (self.base, self.small))
        )


class Curve(BaseModel):
    """D120's main plan at every closed hour: value at each boundary, lowest value in between."""

    start: AwareDatetime
    equity: list[Annotated[Decimal, Field(ge=0, le=10**6)]] = Field(min_length=1)
    low: list[Annotated[Decimal, Field(ge=0, le=10**6)]]

    def valid(self) -> bool:
        return (
            self.start == research.START
            and self.equity[0] == 1
            and len(self.low) == len(self.equity) - 1
        )

    def window(self, since: datetime, until: datetime) -> tuple[Decimal, Decimal] | None:
        """Return and largest fall between two boundaries, None where one of them is missing."""
        a, b = ((x - self.start) // HOUR for x in (since, until))
        if not 0 <= a <= b < len(self.equity) or not self.equity[a]:
            return None
        peak, deepest = self.equity[a], Decimal(0)
        for low, equity in zip(self.low[a:b], self.equity[a + 1 : b + 1], strict=True):
            deepest = max(deepest, 1 - min(low, equity) / peak)
            peak = max(peak, equity)
        return self.equity[b] / self.equity[a] - 1, deepest


def load[T: BaseModel](
    kind: type[T], path: Path, limit: int, valid: Callable[[T], bool]
) -> T | None:
    try:
        with path.open("rb") as stream:
            raw = stream.read(limit + 1)
        if len(raw) <= limit:
            found = kind.model_validate_json(raw)
            if valid(found):
                return found
    except (ValueError, OSError, OverflowError):
        pass
    return None


# --- the same period ------------------------------------------------------------------------


class Pair(NamedTuple):
    """One D121 ledger and D120 between the first fill and one boundary both have confirmed."""

    since: datetime
    until: datetime
    ledger: Decimal
    ledger_fall: Decimal | None  # known only at the ledger's latest boundary
    d120: Decimal
    d120_fall: Decimal

    @property
    def gap(self) -> Decimal:
        return self.ledger - self.d120


def pair(first: datetime, ledger: Ledger, curve: Curve) -> Pair | None:
    for until, total in sorted(ledger.points().items(), reverse=True):
        other = curve.window(first, until)
        if other and until > first:
            latest = until == ledger.settled and ledger.confirmed is not None
            fall = ledger.confirmed.drawdown if latest and ledger.confirmed else None
            return Pair(first, until, total, fall, *other)
    return None


class WeekRow(NamedTuple):
    since: datetime
    d120: Decimal | None
    base: Decimal | None
    small: Decimal | None


def weeks(record: Record, curve: Curve | None) -> list[WeekRow]:
    """Every completed week, newest first."""

    def change(ledger: Ledger, since: datetime) -> Decimal | None:
        values = dict(ledger.weekly)
        if since + WEEK not in values:
            return None
        return values[since + WEEK] / values[since] - 1

    out = []
    count = max(len(record.base.weekly), len(record.small.weekly))
    for i in range(count - 1):
        since = record.first + i * WEEK
        other = curve.window(since, since + WEEK) if curve else None
        row = change(record.base, since), change(record.small, since)
        out.append(WeekRow(since, other[0] if other else None, *row))
    return out[::-1]


class Comparison:
    """Reads the files and keeps the last boundary both sides had confirmed.

    Kept values belong to one record. A trial has no campaign to tell it from another trial, so
    nothing is kept for it.
    """

    def __init__(self, d120: Path | None, d121: Path | None) -> None:
        self.d120, self.d121 = d120, d121
        self.last: dict[str, Pair] = {}
        self.owner: tuple[Any, ...] = ()

    def read(self, now: datetime) -> dict[str, Any]:
        frame = paper.read(self.d120, now)
        curve = record = None
        if self.d120:
            curve = load(Curve, self.d120 / "d120-curve.json", 2**20, Curve.valid)
        if self.d121:
            path = self.d121 / "d121-paper.json"
            record = load(Record, path, 2**18, lambda found: found.valid(now))
        pairs = self.pairs(record, curve) if record else {}
        late = {
            "d120": frame is None or now - frame.at > D120_LATE,
            "d121": record is None or now - record.at > D121_LATE,
        }
        return {
            "frame": frame,
            "record": record,
            "pairs": pairs,
            "weeks": weeks(record, curve) if record else [],
            "late": late,
            "fields": fields(frame, record),
            "mark": mark(frame, record, pairs, late),
        }

    def pairs(self, record: Record, curve: Curve | None) -> dict[str, Pair]:
        owner = record.mode, record.campaign, record.start
        if owner != self.owner or not record.campaign:
            self.owner, self.last = owner, {}
        out: dict[str, Pair] = {}
        for name in NAMES:
            ledger: Ledger = getattr(record, name)
            new = pair(record.first, ledger, curve) if curve else None
            old = self.last.get(name)
            # D120 may be a few minutes behind; a ledger never goes back behind its own boundary.
            if old and ledger.settled and old.until <= ledger.settled:
                new = max((x for x in (new, old) if x), key=lambda x: x.until)
            if new:
                out[name] = new
        self.last = dict(out)
        return out


def problem(found: Problem | None) -> str:
    return f"{found.late} {found.reason}" if found else ""


def fields(frame: paper.Frame | None, record: Record | None) -> dict[str, str]:
    """Values that move between two confirmed hours."""
    out = {}
    if frame:
        main = frame.plans[0]
        out["d120-at"] = fmt.kst(frame.at, "%m.%d %H:%M")
        out["d120-total"] = fmt.signed(main.total_pct) + "%"
        out["d120-risk"] = fmt.money(main.mdd_pct) + "%"
        out["d120-exp"] = "강제청산" if main.liquidated else fmt.pct(main.exposure)
    if record:
        out["d121-at"] = fmt.kst(record.at, "%m.%d %H:%M")
        for name in NAMES:
            out[f"{name}-open"] = percent(getattr(record, name).provisional)
    return out


def percent(value: Decimal | None) -> str:
    return "-" if value is None else fmt.signed(value * 100) + "%"


def mark(
    frame: paper.Frame | None, record: Record | None, pairs: dict[str, Pair], late: dict[str, bool]
) -> str:
    """Changes whenever something other than `fields` does; the page then loads again."""
    seen: list[Any] = [frame.hour if frame else None, *late.values()]
    seen += [p.until for p in pairs.values()]
    if record:
        seen += [record.mode, record.campaign, record.start]
        seen += [record.week.hour if record.week else None]
        seen += [problem(p) for p in (record.collecting, record.planning, record.limits)]
        for x in (record.base, record.small):
            seen += [x.status, x.settled, x.behind, problem(x.problem)]
    return "|".join(str(x) for x in seen)
