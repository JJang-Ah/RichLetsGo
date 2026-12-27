"""Read completed D120 stdout snapshots without importing or starting the runner."""

import json
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

COINS = ("BTC", "ETH", "SOL", "XRP")
# Sizes are shares of equity, not the exchange's leverage setting.
PLANS = {
    "97+ x0.72 (main)": "97점 이상 · 자본의 72%",
    "97+ x0.72, coin x0.36": "코인당 자본의 36%까지",
    "97+ x3": "97점 이상 · 자본의 3배",
    "80/90/97 x1/2/3": "80·90·97점 · 자본의 1·2·3배",
}
START = datetime(2026, 12, 24, tzinfo=UTC)


def _number(value: object, lo: int, hi: int) -> Decimal:
    if not isinstance(value, (Decimal, int)) or isinstance(value, bool):
        raise ValueError
    x = Decimal(value)
    if not x.is_finite() or not lo <= x <= hi:
        raise ValueError
    return x


def _parse(text: str) -> dict[str, Any]:
    header, counts, *lines = text.splitlines()
    period = re.fullmatch(r"2026-12-24 to (\d{4}-\d{2}-\d{2}) \((\d+) days\)", header)
    if not period or len(lines) != 8:
        raise ValueError
    at = datetime.fromisoformat(period[1]).replace(tzinfo=UTC) + timedelta(days=1)
    days = int(period[2])
    if days < 1 or (at - START).days != days or at > datetime.now(UTC):
        raise ValueError
    if not re.fullmatch(rf"decisions {days * 6 + 1} \| 97\+ calls \d+", counts):
        raise ValueError
    plans = []
    for label, name in PLANS.items():
        key, _, body = lines.pop(0).partition("{")
        if key.strip() != label:
            raise ValueError
        row = json.loads("{" + body, parse_float=Decimal)
        count, dead = row["chances"], row["liquidated"]
        if type(count) is not int or count < 0 or type(dead) is not bool:
            raise ValueError
        plans.append(
            (
                name,
                _number(row["total_pct"], -100, 10**12),
                _number(row["mdd_pct"], 0, 100),
                count,
                dead,
            )
        )
    scores = []
    for coin in COINS:
        match = re.fullmatch(rf"latest {coin}USDT score (\d+\.\d) (long|short)", lines.pop(0))
        if not match:
            raise ValueError
        score = _number(Decimal(match[1]), 0, 100)
        scores.append((coin, score, "롱" if match[2] == "long" else "숏"))
    return {"state": "ready", "at": at, "scores": scores, "plans": plans}


def read(path: Path | None, sample: bool) -> dict[str, Any]:
    if path is None:
        if not sample:
            return {"state": "waiting"}
        return {
            "state": "ready",
            "sample": True,
            "at": START + timedelta(days=17),
            "scores": list(
                zip(COINS, map(Decimal, [98, 91, 65, 77]), ("롱", "숏", "롱", "숏"), strict=True)
            ),
            "plans": [
                (name, Decimal(total), Decimal(mdd), count, False)
                for name, (total, mdd, count) in zip(
                    PLANS.values(), [(2, 3, 2), (1, 2, 2), (7, 12, 2), (-3, 16, 6)], strict=True
                )
            ],
        }
    try:
        with path.open("rb") as stream:
            raw = stream.read(16385)
        if len(raw) > 16384:
            raise ValueError
        return _parse(raw.decode("utf-8-sig"))
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        InvalidOperation,
        OverflowError,
        RecursionError,
    ):
        return {"state": "error"}
