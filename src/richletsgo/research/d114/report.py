"""Published output of one run: summary, JSON and ledgers (common rules section 6)."""

import csv
import io
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal, localcontext
from typing import Any

from richletsgo.backtest.codec import encode, primitive

from . import account as gate2
from . import gate1
from .contracts import ContractId, ids_digest
from .model import CONTEXT, ZERO, Order, exact
from .rules import COMMON_HASH, DAY, RULE_ID, Market
from .signals import scan_facts
from .specs import Spec
from .study import Inputs, Outcome

SURVIVAL = "현재 살아 있는 코인만 써서 성적이 실제보다 좋게 나올 수 있음(생존 편향)"
UNPROVEN = "입력을 확인하지 못한 종목 {}개를 빼서 실제와 다를 수 있음"
DEMO = "통과해도 코인 실거래 전에 추가 데모 검증을 거친다."
AT_FREEZE = "입력 동결 시각 F의 상태를 과거 전체에 적용한 탐색이다."
LIMITS = (
    "평가 기간이 짧으면 연환산 수익률의 오차가 크다.",
    "과거 자료를 다시 쓴 탐색이며 통과가 실거래를 승인하지 않는다.",
    "동결 시점의 규격과 위험 구간을 과거에 소급했다.",
    "봉 안의 가격 경로는 알 수 없어 손절을 먼저 적용했다.",
    "강제청산은 mark가 아니라 거래 5분봉 시가로 근사했다.",
)
NOT_RUN = "NOT_RUN"

Row = dict[str, Any]


def iso(at: int | None) -> str | None:
    if at is None:
        return None
    return datetime.fromtimestamp(at / 1000, UTC).isoformat(timespec="milliseconds")


def share(part: Decimal | int, whole: Decimal | int) -> Decimal | None:
    return Decimal(part) / Decimal(whole) if whole else None


def warnings(market: Market, excluded: int = 0) -> list[str]:
    coin = [SURVIVAL, AT_FREEZE, DEMO] if market.name == "coin" else []
    return [*coin, UNPROVEN.format(excluded)] if excluded else coin


def body(inputs: Inputs, outcome: Outcome, run: Mapping[str, Any]) -> Row:
    """`run` carries registration, exclusion, code and time facts from the run device."""
    with localcontext(CONTEXT):
        trades = sorted(
            (t for f in outcome.followed.values() for t in f.trades), key=gate1.trade_order
        )
        market = inputs.market
        return {
            "market": market.name,
            "verdict": outcome.verdict,
            "warnings": warnings(market, len(run["excluded_unproven"])),
            "identity": {
                "rule_id": RULE_ID,
                "common_hash": COMMON_HASH,
                **run,
                "windows": [
                    {
                        "data": [iso(t) for t in s.data],
                        "evaluated": [iso(t) for t in s.trade],
                        "days": (s.trade[1] - s.trade[0]) // DAY,
                        "sessions": sum(
                            s.trade[0] <= x.day < s.trade[1] for x in inputs.calendar(i)
                        ),
                    }
                    for i, s in enumerate(market.segments)
                ],
                "audit": {
                    k: inputs.audit[k]
                    for k in ("status", "gate2_inputs", "counts", "contracts", "data_hash")
                },
            },
            "selection": _selection(inputs),
            "signals": _signals(outcome),
            "specs": _specs(inputs),
            "gate1": outcome.gate1 | _gate1(trades, outcome),
            "gate2": _gate2(inputs, outcome),
            "closed_stocks": _closed_stocks(inputs, outcome, trades),
            "reference_index": None,
            "reference_index_reason": "양쪽 시장의 관문 2 장부가 모두 있을 때만 별도로 만든다.",
            "auxiliary": {
                "status": "경고 평가 불가",
                "reason": "미국 증시 보조 자료를 만들지 않았다.",
            },
            "limits": list(LIMITS),
        }


def _selection(inputs: Inputs) -> Row:
    weeks = inputs.selection["weeks"]
    listed = Counter(
        ContractId(s["symbol"], s["launch"]).text() for w in weeks for s in w["selected"]
    )
    return {
        "weeks": weeks,
        "vacant_slots": sum(w["vacant"] for w in weeks),
        "weeks_per_contract": dict(sorted(listed.items())),
    }


def _signals(outcome: Outcome) -> Row:
    total: Counter[str] = Counter()
    for found in outcome.scans.values():
        total.update(scan_facts(found))
    return {
        "total": dict(sorted(total.items())),
        "held_in_gate1": sum(f.held for f in outcome.followed.values()),
        "by_contract": {c.text(): scan_facts(s) for c, s in outcome.scans.items()},
    }


def _specs(inputs: Inputs) -> Row:
    return {
        "contracts": {c.text(): _spec(s) for c, s in inputs.specs.items()},
        "splits": {c.text(): s for c, s in inputs.evidence.splits.items()},
        "unit": "입력 동결 시점의 조정 단위",
    }


def _spec(spec: Spec) -> Row:
    return {
        "values": spec.values,
        "tiers": len(spec.tiers),
        "split_factor": spec.factor,
        "preserved": sorted(spec.preserved),
        "substitutes": sorted(spec.substitutes),
    }


def _side(order: Order) -> str:
    return "long" if order.signal.side > 0 else "short"


def _year(at: int) -> str:
    return str(datetime.fromtimestamp(at / 1000, UTC).year)


def _gate1(trades: Sequence[gate1.Trade], outcome: Outcome) -> Row:
    keys: dict[str, Callable[[gate1.Trade], str]] = {
        "by_contract": lambda t: t.order.signal.contract.text(),
        "by_year": lambda t: _year(t.order.signal.at),
        "by_side": lambda t: _side(t.order),
        "by_grade": lambda t: encode(t.order.slippage).strip('"'),
        "by_window": lambda t: str(t.order.signal.segment),
        "by_exit": lambda t: t.exit.reason,
    }
    timed = sum(t.exit.reason == "time" for t in trades)
    return {
        "time_exit_share": share(timed, len(trades)),
        "unexpected_settlement_counts": sum(_surprised(t) for t in trades),
        "open_at_end": [
            {"contract": o.signal.contract.text(), "entry": iso(o.signal.at)}
            for f in outcome.followed.values()
            for o in f.unresolved
        ],
        **{name: gate1.groups(trades, key, lambda t: t.net_r) for name, key in keys.items()},
        "concentration": _concentration(trades, keys["by_contract"], lambda t: t.net_r),
    }


def _surprised(trade: gate1.Trade) -> bool:
    """Announced or estimated settlements up to the exit differ from what was settled."""
    expected = sum(at <= trade.exit.at for at in trade.order.due)
    return expected != len(trade.settled)


def _concentration[T](
    rows: Iterable[T], key: Callable[[T], str], value: Callable[[T], Decimal]
) -> Row:
    """Largest contract in the sum of absolute contract results."""
    totals: dict[str, Decimal] = {}
    for row in rows:
        totals[key(row)] = totals.get(key(row), ZERO) + value(row)
    whole = sum((abs(v) for v in totals.values()), ZERO)
    top = max(totals, key=lambda k: (abs(totals[k]), k), default=None)
    return {
        "contract": top,
        "result": None if top is None else totals[top],
        "share_of_absolute_results": None if top is None else share(abs(totals[top]), whole),
    }


def _gate2(inputs: Inputs, outcome: Outcome) -> Row:
    result = outcome.account
    if result is None or outcome.gate2 is None:
        empty = ("conditions", "start", "end", "annual_return", "max_drawdown", "trades")
        # A blocked gate was never judged; a gate that began but could not finish is undecided.
        began = outcome.gate1["verdict"] == gate1.PASS
        return {
            "verdict": gate1.UNDECIDED if began else NOT_RUN,
            "reason": outcome.gate2_reason,
            **dict.fromkeys(empty),
        }
    closed, days = result.closed, result.days
    nets = [c.net for c in closed]
    worst = min(days, key=lambda d: (_day_return(d), d.day), default=None)
    known = len(closed) + len(result.refused) + result.held
    accepted = sum(len(s.orders) for s in outcome.scans.values())
    return {
        **outcome.gate2,
        "reason": None,
        "peak_at": iso(result.peak_at),
        "trough_at": iso(result.trough_at),
        "by_year": _yearly(days),
        "by_window": [
            _money([c for c in closed if c.position.order.signal.segment == i])
            for i in range(len(inputs.market.segments))
        ],
        "by_contract": _by_contract(closed, lambda c: c.position.order.signal.contract.text()),
        "concentration": _concentration(
            closed, lambda c: c.position.order.signal.contract.text(), lambda c: c.net
        ),
        "trades": len(closed),
        "win_rate": share(sum(n > 0 for n in nets), len(nets)),
        "worst_day": None
        if worst is None
        else {"day": iso(worst.day), "return": _day_return(worst)},
        "longest_losing_streak": result.longest_streak,
        "permanent_stop_at": iso(result.stop_at),
        "ended": None if result.ended is None else result.ended | {"at": iso(result.ended["at"])},
        "day_stops": dict(sorted(Counter(d.stopped for d in days if d.stopped).items())),
        "held_signals": result.held,
        "refused": gate2.refusal_counts(result),
        "signals_after_end": accepted - known,
        "contention": {
            "liquidations_at_open": {
                "count": len(result.liquidations),
                "trades": result.liquidations,
            },
            "stop_and_liquidation_in_bar": {
                "count": len(result.overlaps),
                "trades": result.overlaps,
            },
        },
        "costs": {
            "fee": sum((c.fee for c in closed), ZERO),
            "slippage": sum((c.slippage for c in closed), ZERO),
            "funding_net_paid": sum((c.funding for c in closed), ZERO),
            "total": sum((c.fee + c.slippage + c.funding for c in closed), ZERO),
        },
        "risk": {
            "leverage": _count(closed, lambda c: str(c.position.leverage)),
            "maintenance_margin": _count(closed, lambda c: encode(c.position.tier).strip('"')),
            "exposure": result.exposure,
            "most_positions": result.most_positions,
            "turnover": _turnover(days),
        },
        "daily_goal": _goals(closed, days),
    }


def _count(rows: Iterable[gate2.Closed], key: Callable[[gate2.Closed], str]) -> dict[str, int]:
    return dict(sorted(Counter(map(key, rows)).items()))


def _by_contract(rows: Iterable[gate2.Closed], key: Callable[[gate2.Closed], str]) -> Row:
    found: dict[str, list[gate2.Closed]] = {}
    for row in rows:
        found.setdefault(key(row), []).append(row)
    return {k: _money(v) for k, v in sorted(found.items())}


def _money(rows: Sequence[gate2.Closed]) -> Row:
    return {"count": len(rows), "net": sum((c.net for c in rows), ZERO)}


def _day_return(day: gate2.DayRow) -> Decimal:
    return day.end / day.start - 1 if day.start > 0 else ZERO


def _yearly(days: Sequence[gate2.DayRow]) -> Row:
    edges: dict[str, list[Decimal]] = {}
    for day in days:
        edges.setdefault(_year(day.day), [day.start, day.end])[1] = day.end
    return {
        year: {"start": a, "end": b, "return": b / a - 1 if a > 0 else None}
        for year, (a, b) in edges.items()
    }


def _turnover(days: Sequence[gate2.DayRow]) -> Row:
    values = [d.turnover / (2 * d.start) for d in days if d.start > 0]
    return {"mean_per_calendar_day": gate1.mean(values), "max": max(values, default=None)}


def _goals(closed: Sequence[gate2.Closed], days: Sequence[gate2.DayRow]) -> Row:
    later = [c for c in closed if c.position.after_goal]
    reached = [d for d in days if d.goal_at is not None]
    return {
        "calendar_days": _day_facts(days),
        "open_days": _day_facts([d for d in days if d.open_day]),
        "slots_left_when_reached": dict(
            sorted(Counter(str(d.slots_left) for d in reached).items())
        ),
        "equity_change_after_reaching": sum(
            (d.end - d.goal_equity for d in reached if d.goal_equity is not None), ZERO
        ),
        "entries_after_reaching": _money(later),
    }


def _day_facts(days: Sequence[gate2.DayRow]) -> Row:
    returns = [_day_return(d) for d in days]
    count = len(days)
    reached = [d for d in days if d.goal_at is not None]
    made = [d for d in days if d.start > 0 and d.end >= gate2.GOAL * d.start]
    return {
        "days": count,
        "mean_return": gate1.mean(returns),
        "without_entries": sum(d.entries == 0 for d in days),
        "winning": sum(r > 0 for r in returns),
        "losing": sum(r < 0 for r in returns),
        "reached_1pct_intraday": share(len(reached), count),
        "closed_at_1pct": share(len(made), count),
        "reached_then_missed": len([d for d in reached if d not in made]),
    }


def _closed_stocks(inputs: Inputs, outcome: Outcome, trades: Sequence[gate1.Trade]) -> Row | None:
    """Substitutes per gate. Coins never use one, so the table does not apply to them."""
    if inputs.market.name == "coin":
        return None
    result = outcome.account
    marks = [s for t in trades for s in t.settled if s.substituted]
    first = {
        "trades_by_item": _items((t.order.signal.contract, t.order.substituted) for t in trades),
        "trades_with_substitutes": sum(_touched(t) for t in trades),
        "share": share(sum(_touched(t) for t in trades), len(trades)),
        "mark_settlements": len(marks),
        "mark_trades": sum(any(s.substituted for s in t.settled) for t in trades),
        "mark_net_paid_per_unit": sum(
            (s.paid(t.order.signal.side) for t in trades for s in t.settled if s.substituted), ZERO
        ),
        "rejected_with_substitute_tick": dict(
            Counter(
                r.reason
                for s in outcome.scans.values()
                for r in s.rejects
                if "tickSize" in inputs.specs[r.signal.contract].substitutes
            )
        ),
    }
    second = None
    if result is not None:
        closed = result.closed
        used = [
            c
            for c in closed
            if c.position.substituted or any(s.substituted for s in c.position.settled)
        ]
        second = {
            "trades_by_item": _items(
                (c.position.order.signal.contract, c.position.substituted) for c in closed
            ),
            "trades_with_substitutes": len(used),
            "share": share(len(used), len(closed)),
            "mark_settlements": sum(s.substituted for c in closed for s in c.position.settled),
            "mark_trades": sum(any(s.substituted for s in c.position.settled) for c in closed),
            "mark_net_paid": sum(
                (
                    c.position.quantity * s.paid(c.position.side)
                    for c in closed
                    for s in c.position.settled
                    if s.substituted
                ),
                ZERO,
            ),
            "refused_with_substitutes": dict(
                Counter(
                    r.reason
                    for r in result.refused
                    if inputs.specs[r.order.signal.contract].substitutes
                )
            ),
        }
    ended = [c for c, s in inputs.contracts.items() if s.delist is not None and c in inputs.specs]
    replaced = [c for c in ended if inputs.specs[c].substitutes]
    return {
        "contracts_as_recorded": [c.text() for c in ended if c not in replaced],
        "contracts_with_substitutes": {
            c.text(): sorted(inputs.specs[c].substitutes) for c in replaced
        },
        "contracts_sha256": ids_digest(ended),
        "reference": None if inputs.reference is None else inputs.reference.body(),
        "gate1": first,
        "gate2": second,
    }


def _touched(trade: gate1.Trade) -> bool:
    return bool(trade.order.substituted) or any(s.substituted for s in trade.settled)


def _items(rows: Iterable[tuple[ContractId, frozenset[str]]]) -> Row:
    counts = Counter(item for _, items in rows for item in items)
    return dict(sorted(counts.items()))


# --- ledgers ---------------------------------------------------------------------------------


def signal_ledger(outcome: Outcome) -> list[Row]:
    """Every breakout: rejected, hidden by an open unit, or traded with its result."""
    rows = []
    for contract, found in outcome.scans.items():
        followed = outcome.followed[contract]
        done = {t.order.signal.at: t for t in followed.trades}
        left = {o.signal.at for o in followed.unresolved}
        for reject in found.rejects:
            order = reject.order
            rows.append(_signal_row(reject.signal, order) | {"outcome": reject.reason})
        for order in found.orders:
            at = order.signal.at
            row = _signal_row(order.signal, order)
            trade = done.get(at)
            if trade is None:
                rows.append(row | {"outcome": "unresolved" if at in left else "held"})
                continue
            rows.append(row | {"outcome": "trade"} | _trade_row(trade))
    return sorted(rows, key=lambda r: (r["signal"], r["rank"], r["contract"]))


def _signal_row(signal: Any, order: Order | None) -> Row:
    row = {
        "contract": signal.contract.text(),
        "week": iso(signal.week),
        "rank": signal.rank,
        "side": signal.side,
        "setup": iso(signal.setup),
        "signal": iso(signal.at),
    }
    if order is not None:
        row |= {
            "grade_hour": iso(order.hour),
            "turnover": order.turnover,
            "slippage": order.slippage,
            "price": order.price,
            "stop": order.stop,
            "target": order.target,
            "D": order.distance,
            "C": order.cost,
            "expected_settlements": len(order.due),
        }
    return row


def _trade_row(trade: gate1.Trade) -> Row:
    return {
        "exit": iso(trade.exit.at),
        "exit_price": trade.exit.price,
        "exit_reason": trade.exit.reason,
        "settlements": len(trade.settled),
        "gross_r": trade.gross_r,
        "cost_r": trade.cost_r,
        "net_r": trade.net_r,
        **gate1.costs(trade),
    }


def account_ledger(result: gate2.Result) -> list[Row]:
    rows = []
    for closed in result.closed:
        position = closed.position
        rows.append(
            _signal_row(position.order.signal, position.order)
            | {
                "outcome": "trade",
                "exit": iso(closed.exit.at),
                "exit_price": closed.exit.price,
                "exit_reason": closed.exit.reason,
                "quantity": position.quantity,
                "leverage": position.leverage,
                "maintenance_margin": position.tier,
                "liquidation": position.liquidation,
                "settlements": len(position.settled),
                "fee": closed.fee,
                "slippage_paid": closed.slippage,
                "funding": closed.funding,
                "net": closed.net,
                "after_goal": position.after_goal,
            }
        )
    rows += [_signal_row(r.order.signal, r.order) | {"outcome": r.reason} for r in result.refused]
    return sorted(rows, key=lambda r: (r["signal"], r["rank"], r["contract"]))


def daily_ledger(result: gate2.Result) -> list[Row]:
    return [
        {
            "day": iso(d.day),
            "open": d.open_day,
            "start": d.start,
            "end": d.end,
            "return": _day_return(d),
            "entries": d.entries,
            "turnover": d.turnover,
            "stopped": d.stopped,
            "goal_at": iso(d.goal_at),
            "slots_left": d.slots_left,
        }
        for d in result.days
    ]


def table(rows: Sequence[Row]) -> str:
    names = list(dict.fromkeys(name for row in rows for name in row))
    out = io.StringIO()
    writer = csv.DictWriter(out, names, lineterminator="\n", restval="")
    writer.writeheader()
    writer.writerows({k: "" if v is None else primitive(v) for k, v in row.items()} for row in rows)
    return out.getvalue()


# --- summary ---------------------------------------------------------------------------------

TITLES = {"coin": "코인", "stock": "미국 주식"}
NAMES = {"PASS": "통과", "FAIL": "미달", "UNDECIDED": "미판정", NOT_RUN: "실행하지 않음"}


def _show(value: Any, places: str = "0.0001") -> str:
    if value is None:
        return "없음"
    if isinstance(value, Decimal):
        return format(value.quantize(Decimal(places)), "f")
    return str(value)


def _percent(value: Decimal | None) -> str:
    return "없음" if value is None else f"{_show(value * 100, '0.01')}%"


def summary(report: Mapping[str, Any]) -> str:
    """The verdict and, for coins, the survivorship warning come before everything else."""
    one, two = report["gate1"], report["gate2"]
    lines = [
        f"# D114 {TITLES[report['market']]} 결과",
        "",
        f"**판정: {NAMES[report['verdict']]}**",
        "",
    ]
    lines += [f"> {text}" for text in report["warnings"]]
    lines += [""] if report["warnings"] else []
    lines += [
        f"- 규칙 {report['identity']['rule_id']}, 공통 해시 `{report['identity']['common_hash']}`",
        f"- 입력 등록 `{report['identity'].get('registration_sha256')}`",
        f"- 입력 미입증 제외 {len(report['identity']['excluded_unproven'])}건",
        "",
        "## 관문 1",
        "",
        f"- 결과: {NAMES[one['verdict']]}" + (f" ({one['reason']})" if one["reason"] else ""),
        f"- 거래 {one['trades']}건, 진입일 {one['entry_days']}일, 미결 {one['unresolved']}건",
        f"- 평균 순 R {_show(one['mean_net_r'])}"
        f" (총 {_show(one['mean_gross_r'])}, 비용 {_show(one['mean_cost_r'])})",
        f"- 상위 {one['removed_top']}건 제외 평균 {_show(one['mean_net_r_without_top'])},"
        f" 진입일 평균 {_show(one['mean_net_r_by_entry_day'])}",
        "",
        "## 관문 2",
        "",
        f"- 결과: {NAMES[two['verdict']]}" + (f" ({two['reason']})" if two["reason"] else ""),
    ]
    if two["end"] is not None:
        lines += [
            f"- 기말 {_show(two['end'], '0.01')} USDT, 연 복리 {_percent(two['annual_return'])},"
            f" 최대 낙폭 {_percent(two['max_drawdown'])}",
            f"- 거래 {two['trades']}건, 승률 {_percent(two['win_rate'])},"
            f" 총비용 {_show(two['costs']['total'], '0.01')} USDT",
            "- 하루 +1% 장중 도달률(달력일) "
            + _percent(two["daily_goal"]["calendar_days"]["reached_1pct_intraday"]),
        ]
    lines += ["", "## 한계", "", *(f"- {text}" for text in report["limits"]), ""]
    return "\n".join(lines)


@exact
def files(inputs: Inputs, outcome: Outcome, run: Mapping[str, Any]) -> dict[str, str]:
    """File name -> text. Stages that did not run have no ledger instead of an empty one."""
    report = body(inputs, outcome, run)
    prefix = f"D114-{inputs.market.name}"
    result = {
        f"{prefix}-result.md": summary(report),
        f"{prefix}-result.json": encode(report) + "\n",
        f"{prefix}-signals.csv": table(signal_ledger(outcome)),
    }
    if outcome.account is not None:
        result[f"{prefix}-account.csv"] = table(account_ledger(outcome.account))
        result[f"{prefix}-days.csv"] = table(daily_ledger(outcome.account))
    return result


def undecided(market: Market, reason: str, run: Mapping[str, Any]) -> dict[str, str]:
    """An input error during the only run is a result too: undecided, with nothing filled in."""
    notes = warnings(market, len(run["excluded_unproven"]))
    report = {
        "market": market.name,
        "verdict": gate1.UNDECIDED,
        "warnings": notes,
        "identity": {"rule_id": RULE_ID, "common_hash": COMMON_HASH, **run},
        "reason": reason,
        "gate1": None,
        "gate2": None,
    }
    lines = [f"# D114 {TITLES[market.name]} 결과", "", "**판정: 미판정**", ""]
    lines += [*(f"> {text}" for text in notes), "", f"- 사유: {reason}", ""]
    prefix = f"D114-{market.name}"
    return {f"{prefix}-result.md": "\n".join(lines), f"{prefix}-result.json": encode(report) + "\n"}
