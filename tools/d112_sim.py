"""D112 exploratory simulation: index trend filter with ATR sizing (docs/tasks/M2-13)."""

import argparse
import csv
import hashlib
import json
import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from statistics import mean, stdev

ROOT = Path(__file__).resolve().parents[1]
SPEC = ROOT / "docs/tasks/M2-13-d112-index-trend.md"
SYMBOLS = ("SPY", "QQQ")
START, END = "2000-01-03", "2026-10-30"
PERIODS = ((2000, 2008), (2009, 2017), (2018, 2026))
SMA, ATR, MULT, BAND, STEP = 200, 20, 5.0, 0.20, 0.01
SYMBOL_CAP, CASH = 1.5, 10_000.0


@dataclass(frozen=True)
class Bar:
    day: str
    open: float
    high: float
    low: float
    close: float


@dataclass(frozen=True)
class Costs:
    price: float
    fee: float
    funding_day: float


JUDGE = Costs(0.001, 0.00055, 0.0003)
NO_FUNDING = Costs(0.001, 0.00055, 0.0)
FREE = Costs(0.0, 0.0, 0.0)


@dataclass
class Result:
    equity: list[tuple[str, float]] = field(default_factory=list)
    exposure: list[float] = field(default_factory=list)
    pnl: dict[str, float] = field(default_factory=dict)
    costs: dict[str, float] = field(default_factory=lambda: {"price": 0, "fee": 0, "funding": 0})
    entries: int = 0
    stops: int = 0
    trend_exits: int = 0
    resizes: int = 0


def indicators(bars: Sequence[Bar]) -> list[tuple[float, float] | None]:
    """(SMA200, ATR20) known at each close, or None while either is not ready."""
    out: list[tuple[float, float] | None] = []
    ranges = []
    for i, b in enumerate(bars):
        if i:
            c = bars[i - 1].close
            ranges.append(max(b.high, c) - min(b.low, c))
        if i + 1 >= SMA and len(ranges) >= ATR:
            out.append((mean(x.close for x in bars[i + 1 - SMA : i + 1]), mean(ranges[-ATR:])))
        else:
            out.append(None)
    return out


def simulate(
    data: dict[str, Sequence[Bar]], heat: float, costs: Costs, start: str = START
) -> Result:
    """Signals at close t, fills at open t+1. All symbols share sessions from `start` on."""
    index = {s: {b.day: i for i, b in enumerate(bars)} for s, bars in data.items()}
    ready = {s: indicators(bars) for s, bars in data.items()}
    days = [b.day for b in next(iter(data.values())) if b.day >= start]
    if any([b.day for b in bars if b.day >= start] != days for bars in data.values()):
        raise ValueError("sessions differ")
    result = Result(pnl=dict.fromkeys(data, 0.0))
    cash = CASH
    qty = dict.fromkeys(data, 0.0)
    stop = dict.fromkeys(data, 0.0)
    target: dict[str, tuple[float, float]] = {}  # symbol -> (quantity, atr) for the next open

    def trade(s: str, change: float, base: float) -> None:
        nonlocal cash
        side = math.copysign(costs.price, change)
        slip, fill = abs(change) * base * costs.price, base * (1 + side)
        fee = abs(change) * fill * costs.fee
        cash -= change * fill + fee
        result.pnl[s] -= change * fill + fee
        result.costs["price"] += slip
        result.costs["fee"] += fee
        qty[s] = round(qty[s] + change, 8)

    def plan(day: str, equity: float) -> None:
        target.clear()
        for s, bars in data.items():
            i = index[s][day]
            known = ready[s][i]
            if known is None:
                continue
            close, (average, atr) = bars[i].close, known
            wanted = 0.0
            if close > average and equity > 0:
                risk = equity * heat / len(data) / (MULT * atr)
                wanted = math.floor(min(risk, SYMBOL_CAP * equity / close) / STEP + 1e-9) * STEP
            if wanted == 0 or qty[s] == 0 or abs(wanted - qty[s]) > BAND * qty[s]:
                if wanted != qty[s]:
                    target[s] = wanted, atr

    # Indicators known at the last close before the first judged session set the first open.
    before = [b.day for b in next(iter(data.values())) if b.day < start]
    if before and all(before[-1] in index[s] for s in data):
        plan(before[-1], cash)
    for n, day in enumerate(days):
        for s, bars in data.items():
            b = bars[index[s][day]]
            if s in target:
                wanted, atr = target[s]
                held = qty[s]
                if wanted == 0:
                    result.trend_exits += 1
                elif held == 0:
                    result.entries += 1
                else:
                    result.resizes += 1
                trade(s, wanted - held, b.open)
                level = b.open - MULT * atr
                stop[s] = level if held == 0 else max(stop[s], level)
            if qty[s] and b.low <= stop[s]:
                trade(s, -qty[s], min(b.open, stop[s]))
                result.stops += 1
        last = n + 1 == len(days)
        for s, bars in data.items():
            close = bars[index[s][day]].close
            if last and qty[s]:
                trade(s, -qty[s], close)
            elif qty[s]:
                gap = (date.fromisoformat(days[n + 1]) - date.fromisoformat(day)).days
                paid = qty[s] * close * costs.funding_day * gap
                cash -= paid
                result.pnl[s] -= paid
                result.costs["funding"] += paid
        value = sum(qty[s] * bars[index[s][day]].close for s, bars in data.items())
        equity = cash + value
        result.equity.append((day, equity))
        result.exposure.append(value / equity if equity > 0 else 0.0)
        plan(day, equity)
    return result


def metrics(r: Result) -> dict[str, object]:
    values = [CASH] + [v for _, v in r.equity]
    years = (date.fromisoformat(r.equity[-1][0]) - date.fromisoformat(r.equity[0][0])).days / 365.25
    peak, mdd, trough = CASH, 0.0, ""
    for day, v in r.equity:
        peak = max(peak, v)
        if 1 - v / peak > mdd:
            mdd, trough = 1 - v / peak, day
    month_end = {day[:7]: v for day, v in r.equity}
    year_end = {day[:4]: v for day, v in r.equity}

    def returns(ends: dict[str, float]) -> dict[str, float]:
        out, last = {}, CASH
        for k, v in ends.items():
            out[k], last = v / last - 1, v
        return out

    monthly = list(returns(month_end).values())
    spread = stdev(monthly) if len(monthly) > 1 else 0.0
    ends = {int(k): v for k, v in year_end.items()}
    periods = {}
    for lo, hi in PERIODS:
        inside = [v for y, v in ends.items() if lo <= y <= hi]
        earlier = [v for y, v in ends.items() if y < lo]
        if inside:
            periods[f"{lo}-{hi}"] = inside[-1] - (earlier[-1] if earlier else CASH)
    final = values[-1]
    return {
        "final": final,
        "cagr": (final / CASH) ** (1 / years) - 1 if final > 0 else -1.0,
        "mdd": mdd,
        "mdd_day": trough,
        "monthly_mean": mean(monthly),
        "t": mean(monthly) / (spread / math.sqrt(len(monthly))) if spread else 0.0,
        "periods": periods,
        "symbols": r.pnl,
        "yearly": returns(year_end),
        "costs": r.costs,
        "entries": r.entries,
        "stops": r.stops,
        "trend_exits": r.trend_exits,
        "resizes": r.resizes,
        "invested_share": mean(1.0 if e > 0 else 0.0 for e in r.exposure),
        "mean_exposure": mean(r.exposure),
    }


def judge(m: dict[str, object]) -> dict[str, bool]:
    periods, symbols = m["periods"], m["symbols"]
    assert isinstance(periods, dict) and isinstance(symbols, dict)
    return {
        "cagr": float(str(m["cagr"])) >= 0.15,
        "mdd": float(str(m["mdd"])) <= 0.20,
        "monthly": float(str(m["monthly_mean"])) > 0 and float(str(m["t"])) >= 2,
        "periods": all(v > 0 for v in periods.values()),
        "symbols": all(v > 0 for v in symbols.values()),
    }


def load() -> tuple[dict[str, Sequence[Bar]], dict[str, str]]:
    data: dict[str, Sequence[Bar]] = {}
    hashes = {}
    for s in SYMBOLS:
        rows: list[Bar] = []
        for part in ("D112-etf", "D109-etf"):
            path = ROOT / "docs/reports" / part / f"{s}.csv"
            hashes[f"{part}/{s}.csv"] = hashlib.sha256(path.read_bytes()).hexdigest()
            with path.open(encoding="utf-8", newline="") as f:
                for r in csv.DictReader(f):
                    prices = [float(r[k]) for k in ("open", "high", "low", "close")]
                    rows.append(Bar(r["date"], *prices))
        if [b.day for b in rows] != sorted({b.day for b in rows}):
            raise ValueError("dates not strictly increasing")
        data[s] = [b for b in rows if b.day <= END]
    return data, hashes


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    data, hashes = load()
    out: dict[str, object] = {
        "spec_sha256": hashlib.sha256(SPEC.read_bytes()).hexdigest(),
        "inputs": hashes,
        "range": [START, END],
    }
    for name, costs in (("judgment", JUDGE), ("no_funding", NO_FUNDING), ("free", FREE)):
        m = metrics(simulate(data, 0.10, costs))
        passed = judge(m)
        out[name] = {**m, "passed": passed, "all_passed": all(passed.values())}
    out["scale"] = {
        name: {
            str(h): {k: metrics(simulate(data, h, c))[k] for k in ("cagr", "mdd", "t")}
            for h in (0.02, 0.04, 0.06, 0.08, 0.10, 0.15, 0.20)
        }
        for name, c in (("judgment", JUDGE), ("no_funding", NO_FUNDING))
    }
    spy = [b for b in data["SPY"] if b.day >= START]
    hold = Result(equity=[(b.day, CASH * b.close / spy[0].open) for b in spy])
    hold.exposure = [1.0] * len(spy)
    held = metrics(hold)
    out["spy_hold"] = {k: held[k] for k in ("cagr", "mdd", "mdd_day", "t", "yearly")}
    with args.output.open("x", encoding="utf-8", newline="\n") as f:
        json.dump(out, f, indent=2)
        f.write("\n")


if __name__ == "__main__":
    main()
