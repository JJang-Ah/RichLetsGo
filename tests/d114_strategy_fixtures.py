"""Synthetic prices and hand-made orders for the D114 strategy. Never real market data."""

import random
from decimal import Decimal

from richletsgo.research.d114.contracts import Contract, ContractId
from richletsgo.research.d114.model import Order, Session, Signal
from richletsgo.research.d114.rules import DAY, FIVE, HOUR, Market, Segment, epoch
from richletsgo.research.d114.specs import Spec, Tier

D = Decimal
W = epoch("2024-03-04")
LAUNCH = W - 100 * DAY
A, B, C, E = (ContractId(f"SYN{name}USDT", LAUNCH) for name in "ABCE")
TINY = Market("coin", (Segment((W - 40 * DAY, W + 7 * DAY), (W, W + 7 * DAY)),), 10)
# Eight-hourly settlements that cost nothing, unless a test sets its own.
QUIET = [(t, D(0)) for t in range(W - 40 * DAY, W + 8 * DAY, 8 * HOUR)]
DEEP = "10000000"  # hourly turnover far above the cheapest grade


def contract(contract_id=A, delist=None):
    return Contract(contract_id, contract_id.symbol, delist)


def session(day=0):
    return Session(W + day * DAY, W + (day + 1) * DAY)


class Memory:
    """The strategy feed held in dictionaries."""

    def __init__(self):
        self.prices = {}
        self.turnover = {}
        self.settled = {}
        self.marks = {}
        self.substitutes = set()
        self.default_turnover = DEEP

    def bars(self, contract_id, start, end):
        rows = self.prices.get(contract_id, {})
        return {t: rows[t] for t in range(start, end, FIVE) if t in rows}

    def hourly(self, contract_id, start, end):
        given = self.turnover.get(contract_id, {})
        rows = {t: given.get(t, self.default_turnover) for t in range(start, end, HOUR)}
        return {t: v for t, v in rows.items() if v is not None}

    def funding(self, contract_id, segment):
        return self.settled.get((contract_id, segment), QUIET)

    def mark(self, contract_id, at):
        return self.marks.get((contract_id, at), D(100)), (contract_id, at) in self.substitutes


def bar(open_, high=None, low=None, close=None):
    open_ = D(open_)
    close = open_ if close is None else D(close)
    high = max(open_, close) if high is None else D(high)
    low = min(open_, close) if low is None else D(low)
    return open_, high, low, close


def flat_bars(start, end, price="100"):
    return {t: bar(price) for t in range(start, end, FIVE)}


def walk(seed, start, end, *, move=0.004, first=100.0, drift=0.0):
    """Random five-minute bars with cent prices."""
    source = random.Random(seed)
    price, result = first, {}
    for at in range(start, end, FIVE):
        close = max(price * (1 + source.gauss(drift, move)), 1.0)
        high = max(price, close) * (1 + abs(source.gauss(0, move / 2)))
        low = min(price, close) * (1 - abs(source.gauss(0, move / 2)))
        values = [D(f"{v:.2f}") for v in (price, high, low, close)]
        result[at] = values[0], max(values), min(values), values[3]
        price = float(values[3])
    return result


def order(
    contract_id=A,
    at=W + HOUR,
    *,
    side=1,
    price="100",
    stop="98",
    target=None,
    slippage="0.0005",
    unit="0",
    due=(),
    rank=1,
    setup=None,
    day=None,
    segment=0,
):
    price, stop = D(price), D(stop)
    distance = side * (price - stop)
    target = price + 2 * side * distance if target is None else D(target)
    owner = day or Session(at // DAY * DAY, at // DAY * DAY + DAY)
    signal = Signal(
        contract_id,
        segment,
        W,
        rank,
        side,
        at - FIVE if setup is None else setup,
        at,
        owner,
        price,
        stop,
        price,
    )
    return Order(
        signal,
        price,
        stop,
        target,
        distance,
        at // HOUR * HOUR,
        D(200_000_000),
        D(slippage),
        D(unit),
        tuple(due),
    )


def spec(tiers=(("1000000", "0.01", "25"),), **values):
    names = {
        "tickSize": "0.01",
        "qtyStep": "0.001",
        "minOrderQty": "0.001",
        "minNotionalValue": "5",
        "maxMktOrderQty": "1000000",
        "minLeverage": "1",
        "maxLeverage": "25",
        "leverageStep": "0.01",
    }
    merged = {k: D(v) for k, v in (names | values).items()}
    return Spec(merged, tuple(Tier(*map(D, row)) for row in tiers))
