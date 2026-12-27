"""Local display contract for provisional observations, isolated from account state."""

from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, Decimal
from pathlib import Path
from typing import Literal

from pydantic import AwareDatetime, BaseModel, Field

from . import fmt, research


class Coin(BaseModel):
    coin: str
    score: Decimal = Field(ge=0, le=100)
    side: Literal[-1, 0, 1]
    price: Decimal = Field(ge=0.00000001, le=10**12)
    weight: Decimal = Field(ge=-1, le=1)

    @property
    def shown_score(self) -> str:
        """Cut, not rounded, so a score below 97 never reads 97.00."""
        return fmt.num(self.score.quantize(Decimal("0.01"), ROUND_DOWN))


class Plan(BaseModel):
    name: str
    exposure: Decimal = Field(ge=0, le=3.000001)
    total_pct: Decimal = Field(ge=-100, le=10**12)
    mdd_pct: Decimal = Field(ge=0, le=10**12)
    chances: int = Field(ge=0)
    won: int = Field(ge=0)
    liquidated: bool


class Change(BaseModel):
    at: AwareDatetime
    coin: str
    before: Decimal = Field(ge=-1, le=1)
    after: Decimal = Field(ge=-1, le=1)
    open: Decimal = Field(ge=0.00000001, le=10**12)


class Frame(BaseModel):
    at: AwareDatetime
    decision: AwareDatetime
    hour: AwareDatetime
    coins: list[Coin]
    plans: list[Plan]
    events: list[Change] = Field(max_length=20)

    def valid(self, now: datetime) -> bool:
        hour = self.at.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
        return (
            research.START <= self.at <= now + timedelta(seconds=5)
            and self.hour == hour
            and self.decision == hour.replace(hour=hour.hour // 4 * 4)
            and [c.coin for c in self.coins] == [s + "USDT" for s in research.COINS]
            and [p.name for p in self.plans] == list(research.PLANS)
            and all(p.won <= p.chances for p in self.plans)
            and all(
                research.START <= e.at <= self.hour and e.coin in {c.coin for c in self.coins}
                for e in self.events
            )
        )

    def fields(self) -> dict[str, str]:
        fields = {
            "at": fmt.kst(self.at, "%m.%d %H:%M:%S"),
            "total": fmt.signed(self.plans[0].total_pct) + "%",
        }
        for c in self.coins:
            fields[c.coin] = fmt.num(c.price.normalize())
            fields[c.coin + "-weight"] = fmt.pct(c.weight)
        for i, p in enumerate(self.plans):
            fields[f"total-{i}"] = fmt.signed(p.total_pct) + "%"
            fields[f"risk-{i}"] = fmt.money(p.mdd_pct) + "%"
            fields[f"won-{i}"] = f"{p.won} / {p.chances}"
            fields[f"exp-{i}"] = "강제청산" if p.liquidated else fmt.pct(p.exposure)
        return fields


def read(folder: Path | None, now: datetime) -> Frame | None:
    if folder is None:
        return None
    try:
        with (folder / "d120-paper.json").open("rb") as stream:
            raw = stream.read(32769)
        if len(raw) <= 32768:
            frame = Frame.model_validate_json(raw)
            if frame.valid(now):
                return frame
    except (ValueError, OSError, OverflowError):
        pass
    return None
