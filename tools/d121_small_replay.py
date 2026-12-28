"""How far a small D121 account drifts from the plain rules on the 254 known weeks (M2-22b).

python tools/d121_small_replay.py --data <folder> --out docs/reports/D121-small
Reads local research files only. Today's contract limits are applied to the whole past, so this
measures the cost of small orders; it is no new evidence for the strategy.
"""

import argparse
import csv
import json
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

import d121_replay as study
import d121_rules as rules
import d121_small as small
import numpy as np

CAPITALS = (250, 500, 1000, 2500, 10000)
FINE = small.Spec(Decimal("1e-12"), Decimal("1e-12"), Decimal(0), Decimal("1e30"))
KINDS = {"enter": "진입", "add": "추가", "reduce": "축소", "exit": "청산", "flip": "방향 전환"}
REASONS = {"quantity": "수량 단위", "notional": "최소 금액"}


def run(
    market: rules.Market,
    weeks: Sequence[Mapping[str, Any]],
    end: int,
    confidence: Callable[[int, float], Mapping[str, float]],
    capital: int,
    specs: Mapping[str, small.Spec],
) -> dict[str, Any]:
    start = weeks[0]["hour"] + 1
    account = small.SmallAccount.start(Decimal(capital), start)
    exchange = small.Exchange(specs)
    by_hour = {w["hour"] + 1: w for w in weeks}
    values, books, factor = [1.0], [], 0.0
    skips: Counter[str] = Counter()
    count: Counter[str] = Counter()
    asked: Counter[tuple[str, str]] = Counter()  # times a strategy wanted a symbol
    absent: Counter[tuple[str, str]] = Counter()  # and held none of it
    ideal, held, highest = dict.fromkeys("RD", 0.0), dict.fromkeys("RD", 0.0), 0.0

    def settle(hour: int) -> None:
        for symbol in account.settle(market, hour):
            exchange.move(symbol, small.ZERO)
        account.reconcile(exchange.position)
        values.append(float(account.equity) / capital)

    def trade(targets: Mapping[str, Mapping[str, float] | None]) -> None:
        for s in account.trade(market, exchange, targets):
            skips[f"{s.strategy} {KINDS[s.kind]} {REASONS[s.reason]}"] += 1
        for order in account.orders.values():
            count[f"{order.strategy} 주문"] += 1
            if abs(order.quantity) * order.price < specs[order.symbol].notional:
                count["최소 금액 미만으로 낸 청산·축소"] += 1
            if order.kind in ("exit", "reduce") and not order.reduce_only:
                count["순포지션을 늘린 청산·축소"] += 1

    for hour in range(start, end):
        if hour > start:
            settle(hour)
        week = by_hour.get(hour)
        if week:
            factor = week["factor"]
            books.append([float(account.books[s].equity) for s in small.STRATEGIES])
        targets = {"R": week["weights"] if week else None, "D": confidence(hour, factor)}
        before = {s: float(account.books[s].equity) for s in small.STRATEGIES}
        trade(targets)
        for name, weights in targets.items():
            for symbol, weight in (weights or {}).items():
                quantity = float(account.books[name].quantity.get(symbol, small.ZERO))
                price = rules.valid_bar(market, symbol, hour)[0]
                ideal[name] += abs(weight) * before[name]
                held[name] += quantity * price * float(np.sign(weight))
                if weight:
                    asked[name, symbol] += 1
                    absent[name, symbol] += quantity * weight <= 0
        highest = max(highest, account.exposure(market))
        r, d = (account.books[s].quantity for s in small.STRATEGIES)
        shared = [r[s] * d[s] for s in r.keys() & d.keys()]
        count["같은 종목 시간"] += bool(shared)
        count["반대 방향 시간"] += any(x < 0 for x in shared)
    settle(end)
    trade({"R": {}, "D": {}})
    values[-1] = float(account.equity) / capital
    books.append([float(account.books[s].equity) for s in small.STRATEGIES])
    total = {
        k: float(sum(getattr(b, k) for b in account.books.values())) / capital
        for k in ("fees", "funding", "traded")
    }
    money = np.array(values)
    returns = money[study.WEEK :: study.WEEK] / money[: -study.WEEK : study.WEEK] - 1
    n = len(money) - 1
    late = study.LATE - start if study.LATE < end else n // 2
    parts = {
        "연복리%": study.yearly(money[-1], n),
        "최대낙폭%": account.drawdown.deepest,
        "초반연복리%": study.yearly(money[late], late),
        "후반연복리%": study.yearly(money[-1] / money[late], n - late),
        "최고주제외연복리%": study.yearly(money[-1] / (1 + returns.max()), n),
        "최악주%": returns.min(),
        "최고주%": returns.max(),
        "초기자본대비비용%": total["fees"],
        "펀딩%": total["funding"],
    }
    figures = {k: 100 * float(x) for k, x in parts.items()} | {"변동금액배수": total["traded"]}
    wanted = sum(n for (name, _), n in asked.items() if name == "R")
    missed = sum(n for (name, _), n in absent.items() if name == "R")
    return {
        "values": values,
        "books": books,
        "report": {
            "성과": figures,
            "장부별 최종 자산": dict(zip(small.STRATEGIES, books[-1], strict=True)),
            "목표 대비 보유%": {s: 100 * held[s] / ideal[s] for s in ideal if ideal[s]},
            "집계": dict(sorted(count.items())),
            "건너뜀": dict(sorted(skips.items())),
            "못 담음": {
                f"{s} ({unit})": {
                    symbol: f"{n}/{asked[s, symbol]}"
                    for (name, symbol), n in absent.most_common()
                    if name == s and n
                }
                for s, unit in (("R", "주"), ("D", "시간"))
            },
            "R 목표 중 담음": f"{wanted - missed}/{wanted}",
            "최대 노출 배수": highest,
            "끝에 남은 수량": {s: str(q) for s, q in account.net().items()},
        },
    }


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--data", type=Path, required=True)
    p.add_argument("--specs", type=Path, default=study.ROOT / "docs/reports/D121-small/specs.csv")
    p.add_argument("--out", type=Path, required=True)
    a = p.parse_args()
    study.check_inputs(a.data)
    reports = study.ROOT / "docs/reports"
    symbols = (reports / "D121-exploration/symbols.txt").read_text(encoding="utf-8").split()
    history = study.load_history(a.data, symbols, reports / "D98-pool.json")
    weeks = [study.decide(history, h, []) for h in range(study.FIRST, study.END - 1, study.WEEK)]
    traded = sorted({s for w in weeks for s in w["weights"]} | set(study.rec.COINS))
    study.load_traded(history, a.data, traded)
    npz = study.rec.load_history(a.data / "d120-history.npz")
    base = study.confidence_base(npz, study.stamp(study.FIRST)[:10])
    shift = (study.ORIGIN - study.ms(str(study.rec.ORIGIN))) // study.HOUR_MS

    def confidence(hour: int, factor: float) -> dict[str, float]:
        return study.delayed(base, shift, hour, factor)

    # Without limits the account must be the one already replayed in 22a.
    plain = [float(r["equity"]) for r in study.read_csv(reports / "D121-replay/weekly.csv")]
    free = run(history, weeks, study.END, confidence, 250, dict.fromkeys(traded, FINE))
    error = float(np.abs(np.array(free["values"][:: study.WEEK]) - plain).max())
    print(f"without limits: largest weekly difference {error:.3g}", flush=True)
    if error > 1e-8:
        raise SystemExit("without limits the account does not match 22a")

    specs = small.load_specs(a.specs)
    results = {}
    for capital in CAPITALS:
        results[capital] = run(history, weeks, study.END, confidence, capital, specs)
        print(capital, json.dumps(results[capital]["report"], ensure_ascii=False), flush=True)
    report = {
        "검산_주간자본_최대차이": error,
        "제한_없음": free["report"]["성과"],
        "자본별": {str(k): v["report"] for k, v in results.items()},
    }
    a.out.mkdir(parents=True, exist_ok=True)
    (a.out / "result.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n"
    )
    with (a.out / "weekly.csv").open("w", encoding="utf-8", newline="") as stream:
        out = csv.writer(stream, lineterminator="\n")
        out.writerow(["utc", "unlimited", *(str(c) for c in CAPITALS)])
        for i, value in enumerate(plain):
            at = i * study.WEEK
            row = [repr(results[c]["values"][at]) for c in CAPITALS]
            out.writerow([study.stamp(study.FIRST + 1 + at), repr(value), *row])


if __name__ == "__main__":
    main()
