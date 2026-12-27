"""D121 weekly sizing, relative strength and the two ledgers. No data access and no orders.

The rules are in docs/tasks/M2-22-d121-adaptive.md; how they are read is listed in
docs/tasks/M2-22a-d121-replay.md. Hours are integers counted from one origin. Bar h starts at
hour h, and boundary h is the moment that bar opens.
"""

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any, Protocol

import numpy as np

WINDOW = 720  # hours of turnover, closes and listing history before a decision
TREND_DAYS = 90
VOL_DAYS = 28
MIN_TURNOVER = 5e6
TOP = 10
PICKS = 3
FEE = 0.00055
SLIPPAGE = ((2e8, 0.0005), (5e7, 0.0010), (2e7, 0.0015), (0.0, 0.0025))
DELISTING_LOSS = 0.02


class Hold(Exception):
    """Data or evidence is missing, so the calculation stops instead of guessing."""


# --- weekly decision ------------------------------------------------------------------------


def volatility(closes: Any) -> float:
    """Population deviation of simple daily returns over the last 28 days (29 closes)."""
    closes = np.asarray(closes, float)[-(VOL_DAYS + 1) :]
    if len(closes) != VOL_DAYS + 1 or not (np.isfinite(closes) & (closes > 0)).all():
        raise Hold("daily closes are missing or invalid")
    sigma = float((closes[1:] / closes[:-1] - 1).std())
    if sigma < 1e-12:  # rounding noise of a constant return
        raise Hold("the daily returns never changed")
    return sigma


def weekly_factor(closes: Any) -> float:
    """Size of both ledgers for one week, from 90 BTC closes before Monday 00:00."""
    closes = np.asarray(closes, float)
    if len(closes) != TREND_DAYS or not (np.isfinite(closes) & (closes > 0)).all():
        raise Hold("BTC daily closes are missing or invalid")
    size = 1.5 * 0.03 / volatility(closes)
    if closes[-1] <= closes.mean():
        size /= 2
    return min(max(size, 0.5), 2.0)


def rank(symbols: Sequence[str], close: Any, turnover: Any, ended: Any = None) -> list[int]:
    """Columns of the ten most traded contracts over the last 720 hours, largest first.

    A contract that starts late or stops early in the window is not eligible. `ended` marks the
    columns whose early stop is documented; an undocumented one that could have ranked is a Hold,
    and so is a hole between two bars.
    """
    seen = np.isfinite(close) & np.isfinite(turnover)
    if close.shape != (WINDOW, len(symbols)) or turnover.shape != close.shape:
        raise Hold("the window is not 720 hours")
    count = seen.sum(0)
    first, last = seen.argmax(0), WINDOW - 1 - seen[::-1].argmax(0)
    if ((count > 0) & (last - first + 1 != count)).any():
        raise Hold("a bar is missing between two others")
    volume = np.where(seen, turnover, 0).sum(0) / (WINDOW / 24)
    good = [j for j in np.flatnonzero(count == WINDOW).tolist() if volume[j] >= MIN_TURNOVER]
    good.sort(key=lambda j: (-volume[j], symbols[j]))
    if len(good) < TOP:
        raise Hold(f"only {len(good)} contracts are eligible")
    known = np.zeros(len(symbols), bool) if ended is None else np.asarray(ended)
    stopped = (count > 0) & (last < WINDOW - 1) & ~known
    if (stopped & (volume * WINDOW / np.maximum(count, 1) >= volume[good[TOP - 1]])).any():
        raise Hold("a contract that could have ranked stopped without evidence")
    return good[:TOP]


def strongest(names: Sequence[str], closes: Any, factor: float) -> dict[str, float]:
    """Weights of up to three rising contracts. `closes` holds 29 daily closes per ranked name."""
    risk = [volatility(closes[:, i]) for i in range(len(names))]
    gain = closes[-1] / closes[0] - 1
    order = sorted(range(len(names)), key=lambda i: -gain[i] / risk[i])  # stable on ties
    return {names[i]: factor * min(1 / 6, 0.01 / 3 / risk[i]) for i in order[:PICKS] if gain[i] > 0}


# --- costs and settlements ------------------------------------------------------------------


def cost_rate(daily_turnover: float, slippage_times: float = 1) -> float:
    if not daily_turnover >= 0:
        raise Hold("turnover is missing")
    slippage = next(rate for floor, rate in SLIPPAGE if daily_turnover >= floor)
    return FEE + slippage * slippage_times


def check_schedule(times: Sequence[int], start: int, stop: int) -> None:
    """Refuse funding hours in [start, stop] that look incomplete.

    A gap longer than the one before and the one after is a missing settlement. A gap between
    those two is the step onto a new schedule. Settlements missing evenly are not found.
    """
    inside = [t for t in times if start <= t <= stop]
    if any(b <= a for a, b in zip(inside, inside[1:], strict=False)):
        raise Hold("a settlement is repeated or out of order")
    if not set(range(-(-start // 8) * 8, stop + 1, 8)) <= set(inside):
        raise Hold("a 00/08/16 UTC settlement is missing")
    gaps = np.diff(inside)
    if (gaps > 8).any() or ((gaps[1:-1] > gaps[:-2]) & (gaps[1:-1] > gaps[2:])).any():
        raise Hold("a settlement is missing between two others")


# --- ledger ---------------------------------------------------------------------------------


class Market(Protocol):
    def bar(self, symbol: str, hour: int) -> tuple[float, float, float, float] | None:
        """Open, high, low and close, or None when there is no bar."""

    def funding(self, symbol: str, hour: int) -> float | None:
        """The rate settled exactly at `hour`, or None when nothing settled."""

    def daily_turnover(self, symbol: str, hour: int) -> float:
        """Average daily turnover of the 720 bars that ended an hour before `hour`."""

    def delisted(self, symbol: str, hour: int) -> bool:
        """Whether there is evidence that trading had ended by `hour`."""


def valid_bar(market: Market, symbol: str, hour: int) -> tuple[float, float, float, float]:
    bar = market.bar(symbol, hour)
    if bar is None:
        raise Hold(f"{symbol} has no bar at hour {hour}")
    o, h, low, c = bar
    if not (0 < low <= min(o, c) and max(o, c) <= h < float("inf")):
        raise Hold(f"{symbol} has an invalid bar at hour {hour}")
    return bar


@dataclass
class Ledger:
    """One strategy's money. Every boundary is settled once and in order."""

    equity: float
    hour: int
    quantity: dict[str, float] = field(default_factory=dict)
    fees: float = 0.0
    funding: float = 0.0
    traded: float = 0.0

    def settle(self, market: Market, hour: int) -> float:
        """Move to the next boundary: price change, then funding, both on the old quantities."""
        if hour != self.hour + 1:
            raise Hold(f"expected hour {self.hour + 1}, got {hour}")
        change, paid, left = 0.0, 0.0, {}
        for symbol, quantity in self.quantity.items():
            before = valid_bar(market, symbol, self.hour)
            if market.bar(symbol, hour) is None:
                if not market.delisted(symbol, hour):
                    raise Hold(f"{symbol} has no bar at hour {hour} and no delisting record")
                change += quantity * (before[3] - before[0])
                change -= abs(quantity) * before[3] * DELISTING_LOSS
            else:
                change += quantity * (valid_bar(market, symbol, hour)[0] - before[0])
                left[symbol] = quantity
            rate = market.funding(symbol, hour)
            if rate is not None:
                if not abs(rate) < 1:
                    raise Hold(f"{symbol} has an invalid funding rate at hour {hour}")
                paid -= quantity * before[3] * rate
        # Assigned together, so a Hold above leaves the ledger as it was.
        self.equity += change + paid
        self.funding += paid
        self.quantity, self.hour = left, hour
        return self.check()

    def rebalance(
        self, market: Market, weights: Mapping[str, float], slippage_times: float = 1
    ) -> None:
        """Set quantities from the equity before costs, then take the costs."""
        target, cost, moved = {}, 0.0, 0.0
        for symbol in sorted(set(weights) | set(self.quantity)):
            weight, old = weights.get(symbol, 0.0), self.quantity.get(symbol, 0.0)
            if not weight and not old:
                continue
            price = valid_bar(market, symbol, self.hour)[0]
            new = self.equity * weight / price
            if new:
                target[symbol] = new
            if new != old:
                amount = abs(new - old) * price
                moved += amount
                cost += amount * cost_rate(market.daily_turnover(symbol, self.hour), slippage_times)
        self.equity -= cost
        self.fees += cost
        self.traded += moved
        self.quantity = target
        self.check()

    def worst(self, market: Market) -> float:
        """Equity if every holding met its worst price of this hour at the same moment."""
        total = self.equity
        for symbol, quantity in self.quantity.items():
            o, h, low, _ = valid_bar(market, symbol, self.hour)
            total += quantity * ((low if quantity > 0 else h) - o)
        return total

    def check(self) -> float:
        if not 0 < self.equity < float("inf"):
            raise Hold("a ledger has no money left")
        return self.equity

    def dump(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def load(cls, state: Mapping[str, Any]) -> "Ledger":
        return cls(**{**state, "quantity": dict(state["quantity"])})


@dataclass
class Drawdown:
    """Largest fall of the combined money from its highest boundary value."""

    peak: float = 0.0
    deepest: float = 0.0

    def boundary(self, equity: float) -> None:
        self.low(equity)
        self.peak = max(self.peak, equity)

    def low(self, equity: float) -> None:
        if self.peak:
            self.deepest = max(self.deepest, 1 - equity / self.peak)


@dataclass
class Account:
    """Both ledgers, half of the money each. After a Hold, go back to the last saved state."""

    strength: Ledger
    confidence: Ledger
    drawdown: Drawdown

    @classmethod
    def start(cls, hour: int) -> "Account":
        return cls(Ledger(0.5, hour), Ledger(0.5, hour), Drawdown(1.0))

    @property
    def equity(self) -> float:
        return self.strength.equity + self.confidence.equity

    def settle(self, market: Market, hour: int) -> float:
        self.strength.settle(market, hour)
        self.confidence.settle(market, hour)
        self.drawdown.boundary(self.equity)
        return self.equity

    def trade(
        self,
        market: Market,
        strength: Mapping[str, float] | None,
        confidence: Mapping[str, float],
        slippage_times: float = 1,
    ) -> None:
        """Weekly targets for relative strength (None keeps the quantities), hourly for D120."""
        if strength is not None:
            self.strength.rebalance(market, strength, slippage_times)
        self.confidence.rebalance(market, confidence, slippage_times)
        self.drawdown.low(self.strength.worst(market) + self.confidence.worst(market))

    def close(self, market: Market, slippage_times: float = 1) -> float:
        self.strength.rebalance(market, {}, slippage_times)
        self.confidence.rebalance(market, {}, slippage_times)
        self.drawdown.low(self.equity)
        return self.equity

    def dump(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def load(cls, state: Mapping[str, Any]) -> "Account":
        return cls(
            Ledger.load(state["strength"]),
            Ledger.load(state["confidence"]),
            Drawdown(**state["drawdown"]),
        )
