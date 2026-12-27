"""D121 replay on local research files (M2-22a). Reads only; no network, orders or live database.

python tools/d121_replay.py --data <folder> --out docs/reports/D121-replay
Everything is recomputed from the specification and then compared with the exploration files in
docs/reports/D121-exploration. Needs numpy, which is not a dependency of the trader.
"""

import argparse
import csv
import hashlib
import json
import os
import sqlite3
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")

import d120_record as rec
import d121_rules as rules
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
RULE_BLOB = "b80ce50abdef3e0dd0f0bd9a55ca9af8b9cdfd35"  # tools/d120_record.py
INPUTS = {
    "d98-design.sqlite": "6b29476f26beb41ee1fc871bff5514998073bb82579c4c9575b7ca3ff09200e9",
    "d115-late.sqlite": "705e3a2c29d944274a1808b65cd4eac38899e38f8903c8d662c21c55b5697bb0",
    "d120-history.npz": rec.HISTORY_SHA256,
}
HOUR_MS = rec.HOUR_MS
WEEK = 168


def ms(moment: str) -> int:
    return int(np.datetime64(moment, "ms").astype("int64"))


ORIGIN = ms("2021-11-01")


def hour_of(moment: str) -> int:
    return (ms(moment) - ORIGIN) // HOUR_MS


def stamp(hour: int) -> str:
    return str(np.datetime64(ORIGIN + hour * HOUR_MS, "ms"))[:16] + "Z"


FIRST = hour_of("2022-02-07T00")  # first decision; positions start an hour later
LATE = hour_of("2025-01-06T01")
END = hour_of("2026-12-21T01")


# --- inputs ---------------------------------------------------------------------------------


def git_blob(path: Path) -> str:
    body = path.read_bytes().replace(b"\r\n", b"\n")
    return hashlib.sha1(b"blob %d\0" % len(body) + body).hexdigest()


def check_inputs(data: Path) -> None:
    if git_blob(Path(rec.__file__)) != RULE_BLOB:
        raise SystemExit("tools/d120_record.py is not the version the specification names")
    for name, expected in INPUTS.items():
        with (data / name).open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                raise SystemExit(f"{name} is not the registered input")


class History:
    """Hourly bars and settlements of the listed contracts. Hours count from 2021-11-01."""

    def __init__(
        self,
        symbols: Sequence[str],
        hours: int,
        delist: Mapping[str, int],
        life: Mapping[str, tuple[int | None, int | None]] | None = None,
    ) -> None:
        self.symbols, self.hours = list(symbols), hours
        self.column = {s: j for j, s in enumerate(symbols)}
        self.close = np.full((hours, len(symbols)), np.nan)
        self.turnover = np.full((hours, len(symbols)), np.nan)
        self.bars: dict[str, Any] = {}
        self.rates: dict[str, dict[int, float]] = {}
        self.delist = dict(delist)  # first hour without trading, where there is a record
        self.life = dict(life or {})  # recorded first hour and first hour after the end

    def bar(self, symbol: str, hour: int) -> tuple[float, float, float, float] | None:
        o, h, low, c = self.bars[symbol][hour].tolist()
        return None if o != o else (o, h, low, c)

    def funding(self, symbol: str, hour: int) -> float | None:
        return self.rates[symbol].get(hour)

    def daily_turnover(self, symbol: str, hour: int) -> float:
        a, b = hour - 1 - rules.WINDOW, hour - 1
        if a < 0:
            raise rules.Hold("the turnover window starts before the data")
        return float(self.turnover[a:b, self.column[symbol]].sum()) / 30

    def delisted(self, symbol: str, hour: int) -> bool:
        return symbol in self.delist and self.delist[symbol] <= hour

    def excluded(self, hour: int) -> Any:
        """Contracts whose record puts the listing or the end inside the 720 hours before `hour`,
        or the whole window outside their life."""
        life = [self.life.get(s, (None, None)) for s in self.symbols]
        return np.array(
            [
                (first is not None and first > hour - rules.WINDOW)
                or (end is not None and end < hour)
                for first, end in life
            ]
        )


def open_read_only(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)


def load_history(data: Path, symbols: Sequence[str], pool: Path) -> History:
    contracts = json.loads(pool.read_text(encoding="utf-8"))["body"]["contracts"]
    known = {c["symbol"]: c for c in contracts if c["pool"] == "DESIGN"}
    if not set(symbols) <= set(known):
        raise SystemExit("a listed symbol is not in the D98 design pool")
    life = {}
    for symbol in symbols:
        launch, delist = known[symbol]["launch"], known[symbol]["delist"]
        life[symbol] = (
            (launch - ORIGIN) // HOUR_MS if launch else None,
            -((ORIGIN - delist) // HOUR_MS) if delist else None,
        )
    history = History(symbols, END + 1, {}, life)
    for name in ("d98-design.sqlite", "d115-late.sqlite"):
        db = open_read_only(data / name)
        for j, symbol in enumerate(symbols):
            rows = db.execute(
                "select start, close, turnover from bars_1h where symbol = ? and start < ?",
                (symbol, ORIGIN + history.hours * HOUR_MS),
            ).fetchall()
            if rows:
                table = np.array(rows, float)
                at = ((table[:, 0] - ORIGIN) // HOUR_MS).astype(int)
                if (table[:, 0] != ORIGIN + at * HOUR_MS).any() or at.min() < 0:
                    raise SystemExit(f"{symbol} has a bar outside the hourly grid")
                history.close[at, j], history.turnover[at, j] = table[:, 1], table[:, 2]
        db.close()
    seen = np.isfinite(history.close)
    for j, symbol in enumerate(symbols):
        stop, delist = history.hours - int(seen[::-1, j].argmax()), known[symbol]["delist"]
        # the record and the last bar must agree to within the hour that was cut short
        if delist and 0 <= (delist - ORIGIN) / HOUR_MS - stop < 1:
            history.delist[symbol] = stop
    return history


def load_traded(history: History, data: Path, symbols: Sequence[str]) -> None:
    """Full bars and settlements, only for the contracts that are held."""
    for symbol in symbols:
        history.bars[symbol] = np.full((history.hours, 4), np.nan)
        history.rates[symbol] = {}
    for name in ("d98-design.sqlite", "d115-late.sqlite"):
        db, limit = open_read_only(data / name), ORIGIN + history.hours * HOUR_MS
        for symbol in symbols:
            rows = db.execute(
                "select start, open, high, low, close from bars_1h where symbol = ? and start < ?",
                (symbol, limit),
            ).fetchall()
            if rows:
                table = np.array(rows, float)
                history.bars[symbol][((table[:, 0] - ORIGIN) // HOUR_MS).astype(int)] = table[:, 1:]
            for at, rate in db.execute(
                "select time, rate from funding where symbol = ? and time >= ? and time < ?",
                (symbol, ORIGIN, limit),
            ):
                hour = (at - ORIGIN) // HOUR_MS
                if at % HOUR_MS or hour in history.rates[symbol]:
                    raise rules.Hold(f"{symbol} has an unexpected settlement at {at}")
                history.rates[symbol][hour] = float(rate)
        db.close()


# --- decisions ------------------------------------------------------------------------------


def decide(
    history: History, hour: int, assumed: list[tuple[int, str, str]] | None = None
) -> dict[str, Any]:
    """Factor, ranking and relative strength targets decided on a Monday at 00:00.

    With a list for `assumed`, a gap at an edge of the window counts as a listing or an end even
    without a record, as the exploration did, and is written to the list. Only the comparison with
    the exploration may do that; the default stops.
    """
    names, close = history.symbols, history.close
    btc = close[hour - 1 - 24 * (rules.TREND_DAYS - 1) : hour : 24, history.column["BTCUSDT"]]
    factor = rules.weekly_factor(btc)
    window = slice(hour - rules.WINDOW, hour)
    out = history.excluded(hour)
    if assumed is not None:
        seen = np.isfinite(close[window]) & np.isfinite(history.turnover[window])
        for j in np.flatnonzero(~out & ~seen.all(0)).tolist():
            at = np.flatnonzero(seen[:, j])
            if len(at) and at[-1] - at[0] + 1 != len(at):
                continue  # a hole between two bars is never assumed away
            edge = "전체" if not len(at) else "앞" if at[0] else "뒤"
            assumed.append((hour, names[j], edge))
            out[j] = True
    top = rules.rank(names, close[window], history.turnover[window], out)
    daily = close[hour - 1 - 24 * rules.VOL_DAYS : hour : 24][:, top]
    ranked = [names[j] for j in top]
    weights = rules.strongest(ranked, daily, factor)
    return {"hour": hour, "factor": factor, "top": ranked, "weights": weights}


def confidence_base(market: dict[str, Any], first_day: str) -> Any:
    """D120's own hourly weights (97+ at 0.72), counted from the first day of its history."""
    begin, end = rec.hours_since_origin(first_day), len(market["c"])
    hours, points, direction = rec.score(market, rec.quarters(first_day, end))
    plan, limit = next(iter(rec.PLANS.values()))
    return rec.exposures(rec.recorded(hours, begin), points, direction, plan, limit)


def delayed(base: Any, shift: int, hour: int, factor: float) -> dict[str, float]:
    """The weights D120 placed an hour ago, at the size that is valid now."""
    row = (base[hour - 1 + shift] * factor).tolist()
    return dict(zip(rec.COINS, row, strict=True))


# --- replay ---------------------------------------------------------------------------------


def replay(
    market: rules.Market,
    weeks: Sequence[Mapping[str, Any]],
    end: int,
    confidence: Callable[[int, float], Mapping[str, float]],
    slippage_times: float = 1,
) -> dict[str, Any]:
    """The account from the first decision to `end`. A later first week is a fresh start."""
    start = weeks[0]["hour"] + 1
    account = rules.Account.start(start)
    by_hour = {w["hour"] + 1: w for w in weeks}
    values, lows, ledgers, factor = [account.equity], [], [], 0.0
    active = np.zeros(3)  # relative strength, confidence, either
    for hour in range(start, end):
        if hour > start:
            values.append(account.settle(market, hour))
        week = by_hour.get(hour)
        if week:
            factor = week["factor"]
            ledgers.append((account.strength.equity, account.confidence.equity))
        account.trade(
            market, week["weights"] if week else None, confidence(hour, factor), slippage_times
        )
        r, d = bool(account.strength.quantity), bool(account.confidence.quantity)
        active += (r, d, r or d)
        lows.append(account.strength.worst(market) + account.confidence.worst(market))
    account.settle(market, end)
    values.append(account.close(market, slippage_times))
    ledgers.append((account.strength.equity, account.confidence.equity))
    both = (account.strength, account.confidence)
    return {
        "values": np.array(values),
        "lows": np.array(lows),
        "ledgers": ledgers,
        "mdd": account.drawdown.deepest,
        "fees": sum(x.fees for x in both),
        "funding": sum(x.funding for x in both),
        "traded": sum(x.traded for x in both),
        "active": (active / (end - start)).tolist(),
    }


def yearly(growth: float, hours: int) -> float:
    return float(growth ** (365.25 * 24 / hours) - 1)


def deepest_fall(values: Any, lows: Any) -> float:
    """Drawdown from the first value on. lows[i] is the worst mark between values i and i + 1."""
    peak = np.maximum.accumulate(values)[:-1]
    return float(max(0.0, (1 - np.minimum(lows, values[1:]) / peak).max()))


def summary(result: dict[str, Any], fresh: dict[str, Any], late: int) -> dict[str, float]:
    """`late` is the index of the first boundary of the second half, where `fresh` starts anew."""
    v = result["values"]
    n, weekly = len(v) - 1, v[::WEEK]
    returns = weekly[1:] / weekly[:-1] - 1
    figures = {
        "누적%": v[-1] - 1,
        "연복리%": yearly(v[-1], n),
        "최대낙폭%": result["mdd"],
        "초반연복리%": yearly(v[late], late),
        "후반연복리%": yearly(v[-1] / v[late], n - late),
        "최고주제외연복리%": yearly(v[-1] / (1 + returns.max()), n),
        "최악주%": returns.min(),
        "최고주%": returns.max(),
        "후반최대낙폭%": deepest_fall(v[late:], result["lows"][late:]),
        "후반새출발연복리%": yearly(fresh["values"][-1], n - late),
        "후반새출발낙폭%": fresh["mdd"],
        "초기자본대비비용%": result["fees"],
        "펀딩%": result["funding"],
        "평균운용시간%": sum(result["active"][:2]) / 2,
        "하나라도보유시간%": result["active"][2],
    }
    return {k: float(x) * 100 for k, x in figures.items()} | {"변동금액배수": result["traded"]}


# --- comparison -----------------------------------------------------------------------------

INFORMAL = ("초기자본대비비용%", "펀딩%", "평균운용시간%", "변동금액배수")
PUBLISHED = (
    "누적%",
    "연복리%",
    "최대낙폭%",
    "초반연복리%",
    "후반연복리%",
    "최고주제외연복리%",
    "최악주%",
    "최고주%",
    "후반최대낙폭%",
    "후반새출발연복리%",
    "후반새출발낙폭%",
)


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def compare(
    folder: Path,
    weeks: Sequence[Mapping[str, Any]],
    results: Mapping[int, dict[str, Any]],
    figures: Mapping[int, Mapping[str, float]],
) -> dict[str, Any]:
    """Differences from the published files. `failures` holds the first mismatch of each kind."""
    failures: list[str] = []
    allocations = read_csv(folder / "allocations.csv")
    weekly = read_csv(folder / "follow-weekly.csv")
    if len(allocations) != len(weeks) or len(weekly) != len(weeks) + 1:
        raise SystemExit("the exploration files do not have the expected weeks")
    worst = {"factor": 0.0, "weight": 0.0, "equity": 0.0}

    def note(kind: str, where: str, difference: float) -> None:
        if difference > 1e-8 and worst[kind] <= 1e-8:
            failures.append(f"{kind} first differs at {where} by {difference:.3g}")
        worst[kind] = max(worst[kind], difference)

    for row, week in zip(allocations, weeks, strict=True):
        day = stamp(week["hour"])[:10]
        pairs = (p.split("=") for p in row["relative_strength_scaled_weights"].split())
        weights = {s: float(x) for s, x in pairs}
        same = row["monday_utc"] == day and row["top10"].split() == week["top"]
        if not same or set(weights) != set(week["weights"]):
            failures.append(f"ranking or picks differ on {day}")
            break
        note("factor", day, abs(float(row["factor"]) - week["factor"]))
        for symbol, weight in weights.items():
            note("weight", f"{day} {symbol}", abs(weight - week["weights"][symbol]))
    for i, (row, value) in enumerate(zip(weekly, results[1]["values"][::WEEK], strict=True)):
        if row["UTC 01:00"] != stamp(weeks[0]["hour"] + i * WEEK)[:10]:
            raise SystemExit(f"weekly row {i} has another date")
        note("equity", row["UTC 01:00"], abs(float(row["유동 비중"]) - value))
    informal = {}
    rows = [r for r in read_csv(folder / "follow.csv") if r["방식"] == "유동 비중"]
    if sorted(r["슬리피지배수"] for r in rows) != ["1", "2"] or sorted(figures) != [1, 2]:
        raise SystemExit("follow.csv must hold one row for each slippage")
    unknown = set(rows[0]) - {"방식", "슬리피지배수", *PUBLISHED, *INFORMAL}
    if unknown or not {*PUBLISHED, *INFORMAL} <= set(rows[0]):
        raise SystemExit("follow.csv does not have the expected columns")
    checked = 0
    for row in rows:
        times = int(row["슬리피지배수"])
        for name in INFORMAL:
            informal[f"x{times} {name}"] = [float(row[name]), round(figures[times][name], 4)]
        for name in PUBLISHED:
            published, value = float(row[name]), figures[times][name]
            checked += 1
            if round(value, 4) != published:
                failures.append(f"x{times} {name}: published {published}, replay {value:.6f}")
    return {
        "failures": failures,
        "published_checked": checked,
        "largest_difference": worst,
        "informal": informal,
    }


# --- look-ahead -----------------------------------------------------------------------------


def check_future(history: History, weeks: Sequence[Mapping[str, Any]], npz: Any, base: Any) -> int:
    """Scramble everything after a few decisions; what was decided before must not move."""
    rng, checked = np.random.default_rng(122), 0
    picked = [weeks[i] for i in np.linspace(0, len(weeks) - 1, 5).astype(int)]
    for week in picked:
        cut = week["hour"]
        other = History(history.symbols, history.hours, history.delist, history.life)
        other.close, other.turnover = history.close.copy(), history.turnover.copy()
        shape = other.close[cut:].shape
        other.close[cut:] = rng.uniform(1, 1000, shape)
        other.turnover[cut:] = rng.uniform(0, 1e10, shape)
        if decide(other, cut, []) != week:
            raise SystemExit(f"the decision of {stamp(cut)} depends on later prices")
        checked += 1
    shift = (ORIGIN - ms(str(rec.ORIGIN))) // HOUR_MS
    for week in picked[1:-1]:
        cut = week["hour"] + shift
        early = {k: npz[k][:cut] for k in "ohlcf"} | {"live": npz["live"]}
        before = confidence_base(early, stamp(weeks[0]["hour"])[:10])
        if not np.array_equal(before, base[:cut]):
            raise SystemExit(f"D120 weights before {stamp(week['hour'])} depend on later prices")
        checked += 1
    return checked


# --- command --------------------------------------------------------------------------------


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--data", type=Path, required=True)
    p.add_argument("--exploration", type=Path, default=ROOT / "docs/reports/D121-exploration")
    p.add_argument("--pool", type=Path, default=ROOT / "docs/reports/D98-pool.json")
    p.add_argument("--out", type=Path, required=True)
    a = p.parse_args()
    check_inputs(a.data)
    symbols = (a.exploration / "symbols.txt").read_text(encoding="utf-8").split()
    history = load_history(a.data, symbols, a.pool)
    assumed: list[tuple[int, str, str]] = []
    weeks = [decide(history, hour, assumed) for hour in range(FIRST, END - 1, WEEK)]
    load_traded(history, a.data, sorted({s for w in weeks for s in w["weights"]} | set(rec.COINS)))
    for week in weeks:
        for symbol in week["weights"]:
            stop = min(week["hour"] + 1 + WEEK + 24, history.hours - 1)
            rules.check_schedule(sorted(history.rates[symbol]), week["hour"] - 23, stop)
    for coin in rec.COINS:
        rules.check_schedule(sorted(history.rates[coin]), FIRST - 23, history.hours - 1)
    npz = rec.load_history(a.data / "d120-history.npz")
    base = confidence_base(npz, stamp(FIRST)[:10])
    shift = (ORIGIN - ms(str(rec.ORIGIN))) // HOUR_MS

    def confidence(hour: int, factor: float) -> dict[str, float]:
        return delayed(base, shift, hour, factor)

    results = {k: replay(history, weeks, END, confidence, k) for k in (1, 2)}
    second = [w for w in weeks if w["hour"] + 1 >= LATE]
    figures = {
        k: summary(r, replay(history, second, END, confidence, k), LATE - FIRST - 1)
        for k, r in results.items()
    }
    checks = compare(a.exploration, weeks, results, figures)
    ended = [
        s
        for j, s in enumerate(symbols)
        if np.isnan(history.close[-1, j]) and s not in history.delist
    ]
    report = {
        "inputs": INPUTS,
        "rule_blob": RULE_BLOB,
        "bars": [stamp(0), stamp(END)],
        "weeks": len(weeks),
        "symbols": len(symbols),
        "ranked_symbols": len({s for w in weeks for s in w["top"]}),
        "ended_without_record": ended,
        "assumed": {
            "weeks": len({h for h, _, _ in assumed}),
            "weeks_without": len(weeks) - len({h for h, _, _ in assumed}),
            "by_symbol": {
                s: f"{edge} {n}주"
                for (s, edge), n in sorted(Counter(a[1:] for a in assumed).items())
            },
        },
        "future_checks": check_future(history, weeks, npz, base),
        "figures": {f"x{k}": v for k, v in figures.items()},
        "comparison": checks,
    }
    a.out.mkdir(parents=True, exist_ok=True)
    (a.out / "result.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n"
    )
    with (a.out / "weekly.csv").open("w", encoding="utf-8", newline="") as stream:
        out = csv.writer(stream, lineterminator="\n")
        out.writerow(["utc", "equity", "strength", "confidence"])
        for i, (strength, confident) in enumerate(results[1]["ledgers"]):
            at = stamp(FIRST + 1 + i * WEEK)
            out.writerow([at, repr(strength + confident), repr(strength), repr(confident)])
    print(json.dumps(report, ensure_ascii=False, indent=1))
    if checks["failures"]:
        raise SystemExit("the replay does not match the exploration")


if __name__ == "__main__":
    main()
