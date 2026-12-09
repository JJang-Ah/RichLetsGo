"""D109 offline ETF replay. Prices and account quantities are Decimal; indicators are float64."""

import csv
import math
from collections import Counter, deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal as D
from pathlib import Path
from statistics import stdev
from typing import Any

SYMBOLS = ("QQQ", "SPY")
START = date(2009, 1, 2)
END = date(2026, 10, 30)
INITIAL = D(10000)
ZERO = D(0)


@dataclass(frozen=True)
class Bar:
    open: D
    high: D
    low: D
    close: D


def read_csv(path: Path) -> dict[date, Bar]:
    bars = {}
    with path.open(encoding="utf-8", newline="") as stream:
        reader = csv.reader(stream)
        if next(reader, []) != ["date", "open", "high", "low", "close"]:
            raise ValueError("invalid CSV header")
        for day, *fields in reader:
            d = date.fromisoformat(day)
            if d in bars or len(fields) != 4:
                raise ValueError("duplicate session or malformed row")
            o, h, low, c = map(D, fields)
            if (
                not all(v.is_finite() and v > 0 for v in (o, h, low, c))
                or low > min(o, c)
                or h < max(o, c)
            ):
                raise ValueError("invalid OHLC")
            bars[d] = Bar(o, h, low, c)
    return bars


@dataclass(frozen=True)
class Signal:
    enter: bool
    leave: bool
    atr: D


class Indicators:
    def __init__(self) -> None:
        self.closes: deque[float] = deque(maxlen=200)
        self.n = 0
        self.gain = self.loss = self.atr = 0.0

    def update(self, b: Bar) -> Signal:
        c, h, low = float(b.close), float(b.high), float(b.low)
        prev = self.closes[-1] if self.closes else c
        self.closes.append(c)
        self.n += 1
        tr = max(h - low, abs(h - prev), abs(low - prev))
        if self.n <= 10:
            self.atr += tr
            if self.n == 10:
                self.atr /= 10
        else:
            self.atr = (9 * self.atr + tr) / 10
        up, down = max(0.0, c - prev), max(0.0, prev - c)
        if self.n <= 3:
            self.gain += up / 2
            self.loss += down / 2
        else:
            self.gain = (self.gain + up) / 2
            self.loss = (self.loss + down) / 2
        rsi = 100 - 100 / (1 + self.gain / self.loss) if self.loss else (100 if self.gain else 50)
        prices = list(self.closes)
        return Signal(
            len(prices) == 200 and c > math.fsum(prices) / 200 and rsi < 10,
            len(prices) >= 5 and c > math.fsum(prices[-5:]) / 5,
            D(str(self.atr)),
        )


@dataclass(frozen=True)
class Terms:
    step: D
    minimum: D

    def __post_init__(self) -> None:
        if not all(v.is_finite() and v > 0 for v in (self.step, self.minimum)):
            raise ValueError("invalid lot specification")


@dataclass
class Position:
    qty: D
    stop: D
    paid: D
    entered: date
    funding: D = ZERO
    days: int = 0


@dataclass(frozen=True)
class Trade:
    symbol: str
    entered: date
    exited: date
    days: int
    reason: str
    pnl: D


class Ledger:
    def __init__(self, terms: Mapping[str, Terms], costs: bool) -> None:
        self.terms = terms
        self.half_impact = D(".0005") if costs else ZERO
        self.fee = D(".00055") if costs else ZERO
        self.rate = D(".0003") if costs else ZERO
        self.cash = INITIAL
        self.pos: dict[str, Position] = {}
        self.entries: dict[str, tuple[D, D]] = {}
        self.exits: dict[str, str] = {}
        self.trades: list[Trade] = []
        self.skipped: Counter[str] = Counter()
        self.charges = dict.fromkeys(("slippage", "tracking", "fee", "funding"), ZERO)
        self.closes: list[tuple[date, D]] = []
        self.exhaustion: tuple[date, str, D] | None = None
        self.exposed = self.sessions = self.open_limit_excess = 0

    def fill(self, qty: D, price: D, buy: bool) -> D:
        nominal = qty * price
        impact = nominal * self.half_impact
        executed = nominal + (2 * impact if buy else -2 * impact)
        fee = executed * self.fee
        self.charges["slippage"] += impact
        self.charges["tracking"] += impact
        self.charges["fee"] += fee
        return executed + fee if buy else executed - fee

    def sell(self, s: str, day: date, price: D, reason: str) -> None:
        p = self.pos.pop(s)
        proceeds = self.fill(p.qty, price, False)
        self.cash += proceeds
        self.trades.append(Trade(s, p.entered, day, p.days, reason, proceeds - p.paid - p.funding))

    def equity(self, prices: Mapping[str, D]) -> D:
        return self.cash + sum(p.qty * prices[s] for s, p in self.pos.items())

    def depleted(self, day: date, phase: str, prices: Mapping[str, D]) -> bool:
        value = self.equity(prices)
        if value > 0:
            return False
        self.exhaustion = (day, phase, value)
        for s in sorted(self.pos):
            self.sell(s, day, prices[s], "capital_exhausted")
        self.entries.clear()
        self.exits.clear()
        return True

    def reserve(self, prices: Mapping[str, D], signals: Mapping[str, Signal], equity: D) -> None:
        held = sum(p.qty * prices[s] for s, p in self.pos.items() if s not in self.exits)
        room = 3 * equity - held
        sizes = {}
        for s in SYMBOLS:
            sig = signals[s]
            if s in self.pos or not sig.enter:
                continue
            if not sig.atr or room <= 0:
                self.skipped["atr_zero" if not sig.atr else "no_capacity"] += 1
                continue
            sizes[s] = min(D(".02") * equity / (3 * sig.atr), D("1.5") * equity / prices[s])
        total = sum(q * prices[s] for s, q in sizes.items())
        scale = room / total if total > room and total else D(1)
        for s, q in sizes.items():
            lot = self.terms[s]
            qty = (q * scale // lot.step) * lot.step
            if qty < lot.minimum:
                self.skipped["below_minimum"] += 1
            else:
                self.entries[s] = (qty, 3 * signals[s].atr)

    def session(
        self,
        day: date,
        following: date | None,
        bars: Mapping[str, Bar],
        signals: Mapping[str, Signal],
    ) -> None:
        self.sessions += 1
        opens = {s: b.open for s, b in bars.items()}
        closes = {s: b.close for s, b in bars.items()}
        for s in sorted(self.pos):
            if s in self.exits or opens[s] <= self.pos[s].stop:
                self.sell(s, day, opens[s], self.exits.get(s, "gap_stop"))
        self.exits.clear()
        for s, (qty, distance) in sorted(self.entries.items()):
            paid = self.fill(qty, opens[s], True)
            self.cash -= paid
            self.pos[s] = Position(qty, opens[s] - distance, paid, day)
        if self.entries:
            eq = self.equity(opens)
            amounts = [p.qty * opens[s] for s, p in self.pos.items()]
            if any(v > D("1.5") * eq for v in amounts) or sum(amounts) > 3 * eq:
                self.open_limit_excess += 1
        self.entries.clear()
        self.exposed += bool(self.pos)
        if self.depleted(day, "open", opens):
            return
        for s in sorted(self.pos):
            p = self.pos[s]
            p.days += 1
            if bars[s].low <= p.stop:
                self.sell(s, day, p.stop, "intraday_stop")
            elif following:
                funding = self.rate * (following - day).days * p.qty * closes[s]
                self.cash -= funding
                self.charges["funding"] += funding
                p.funding += funding
        eq = self.equity(closes)
        self.closes.append((day, eq))
        if self.depleted(day, "close", closes):
            return
        if following is None:
            for s in sorted(self.pos):
                self.sell(s, day, closes[s], "forced")
            self.depleted(day, "after_forced", closes)
            return
        for s, p in self.pos.items():
            if signals[s].leave:
                self.exits[s] = "signal"
            elif p.days == 10:
                self.exits[s] = "time"
        self.reserve(closes, signals, eq)


def gates(
    n: int,
    mean: D | None,
    t: D | None,
    cagr: D | None,
    mdd: D,
    trimmed: D,
    periods: Sequence[D],
    symbols: Sequence[D],
) -> dict[str, bool]:
    return dict(
        trades=n >= 100,
        monthly=mean is not None and mean > 0 and t is not None and t >= 2,
        cagr=cagr is not None and cagr >= D(".15"),
        mdd=mdd <= D(".20"),
        trimmed=trimmed > 0,
        periods=all(v > 0 for v in periods),
        symbols=all(v > 0 for v in symbols),
    )


def summary(book: Ledger) -> dict[str, Any]:
    end = book.cash
    month_end = {day.strftime("%Y-%m"): eq for day, eq in book.closes}
    month_end["2026-10"] = end
    months: dict[str, D | None] = {}
    prior = INITIAL
    failed_month = book.exhaustion[0].strftime("%Y-%m") if book.exhaustion else None
    for year in range(START.year, END.year + 1):
        for m in range(1, 13):
            key = f"{year}-{m:02}"
            if key > "2026-10":
                break
            if failed_month and key >= failed_month:
                months[key] = None
            else:
                eq = month_end[key]
                months[key] = eq / prior - 1
                prior = eq
    values = [v for v in months.values() if v is not None]
    mean = sum(values, ZERO) / len(values) if len(values) == 214 else None
    sd = stdev(values) if mean is not None else ZERO
    t = mean * D(214).sqrt() / sd if mean is not None and sd else None
    cagr = (
        (end / INITIAL) ** (D("365.25") / (END - date(2008, 12, 31)).days) - 1 if end > 0 else None
    )
    peak = INITIAL
    mdd = ZERO
    for eq in [*(e for _, e in book.closes), end]:
        peak = max(peak, eq)
        mdd = max(mdd, 1 - eq / peak)
    trades = book.trades
    k = (len(trades) + 19) // 20
    trimmed = sum(
        (tr.pnl for tr in sorted(trades, key=lambda tr: (-tr.pnl, tr.entered, tr.symbol))[k:]), ZERO
    )
    periods = [ZERO] * 3
    by_symbol = dict.fromkeys(SYMBOLS, ZERO)
    annual = dict.fromkeys(range(2009, 2027), ZERO)
    for tr in trades:
        periods[int(tr.entered.year >= 2015) + int(tr.entered.year >= 2021)] += tr.pnl
        by_symbol[tr.symbol] += tr.pnl
        annual[tr.entered.year] += tr.pnl
    passed = gates(len(trades), mean, t, cagr, mdd, trimmed, periods, list(by_symbol.values()))
    return dict(
        verdict="GO" if not book.exhaustion and all(passed.values()) else "NO_GO",
        reason="CAPITAL_EXHAUSTED" if book.exhaustion else None,
        exhaustion=book.exhaustion,
        N=len(trades),
        E_end=end,
        monthly_returns=months,
        monthly_mean=mean,
        t=t,
        cagr=cagr,
        mdd=mdd,
        top_removed=k,
        trimmed_pnl=trimmed,
        subperiod_pnl=periods,
        symbol_pnl=by_symbol,
        annual_pnl=annual,
        passed=passed,
        costs=book.charges,
        skipped=dict(book.skipped),
        exit_reasons=dict(Counter(tr.reason for tr in trades)),
        mean_holding_sessions=D(sum(tr.days for tr in trades)) / len(trades) if trades else None,
        exposed_sessions=book.exposed,
        processed_sessions=book.sessions,
        exposure_session_ratio=D(book.exposed) / book.sessions if book.sessions else None,
        open_limit_excess_sessions=book.open_limit_excess,
    )


def study(
    csv_paths: Mapping[str, Path], terms: Mapping[str, Terms], calendar: Sequence[date]
) -> dict[str, Any]:
    """The caller supplies the independently pinned XNYS session sequence (stage c)."""
    if set(csv_paths) != set(SYMBOLS) or set(terms) != set(SYMBOLS):
        raise ValueError("expected SPY and QQQ")
    if (
        not calendar
        or list(calendar) != sorted(set(calendar))
        or calendar[0] != date(2004, 1, 2)
        or calendar[-1] != END
        or START not in calendar
    ):
        raise ValueError("invalid calendar scope")
    expected = set(calendar)
    series = {s: read_csv(csv_paths[s]) for s in SYMBOLS}
    if any(rows.keys() - expected for rows in series.values()):
        raise ValueError("non-session row")
    if any(expected - rows.keys() for rows in series.values()):
        return {"verdict": "INDETERMINATE", "reason": "MISSING_SESSION"}
    indicators = {s: Indicators() for s in SYMBOLS}
    ledgers = {
        key: Ledger(terms, costs) for key, costs in (("judgment", True), ("zero_cost", False))
    }
    for i, day in enumerate(calendar):
        bars = {s: series[s][day] for s in SYMBOLS}
        signals = {s: indicators[s].update(bars[s]) for s in SYMBOLS}
        if day >= START:
            following = calendar[i + 1] if i + 1 < len(calendar) else None
            for book in ledgers.values():
                if not book.exhaustion:
                    book.session(day, following, bars, signals)
    return {key: summary(book) for key, book in ledgers.items()}
