"""Synthetic D114 exchange and evidence. No real prices, no network, no D98 dataset."""

import json
from collections import defaultdict
from urllib.parse import parse_qs, urlsplit

from richletsgo.backtest.codec import digest
from richletsgo.marketdata.bybit_public import RetryPolicy
from richletsgo.research.d114.evidence import SCHEMA, parse_evidence
from richletsgo.research.d114.guard import Client, Guard
from richletsgo.research.d114.rules import COIN, DAY, FIVE, HOUR, Market, Segment, epoch

# One evaluated week each, so the full pipelines stay small.
W = epoch("2024-03-04")
SPAN = (Segment((W - 40 * DAY, W + 7 * DAY), (W, W + 7 * DAY)),)
TINY_COIN = Market("coin", SPAN, 2)
TINY_STOCK = Market("stock", SPAN, 2)
OLD = W - 100 * DAY
START = W - 40 * DAY


def pool(*contracts):
    """contracts: (symbol, launch, asset, delist or None[, pool])."""
    rows = [
        {
            "symbol": c[0],
            "launch": c[1],
            "key": c[2],
            "delist": c[3],
            "status": "Closed" if c[3] else "Trading",
            "pool": c[4] if len(c) > 4 else "DESIGN",
            "excluded_reason": None,
            "priority": [1, c[1], c[0]],
        }
        for c in contracts
    ]
    body = {"rule_version": "D98-pool-v1", "contracts": rows}
    return {"body": body, "sha256": digest(body)}


def item(symbol, launch=OLD, status="Trading", end=0, **extra):
    return {
        "symbol": symbol,
        "launchTime": str(launch),
        "deliveryTime": str(end),
        "status": status,
        "contractType": "LinearPerpetual",
        "quoteCoin": "USDT",
        "settleCoin": "USDT",
        "priceFilter": {"tickSize": "0.01"},
        "lotSizeFilter": {
            "qtyStep": "0.1",
            "minOrderQty": "0.1",
            "minNotionalValue": "5",
            "maxMktOrderQty": "1000",
        },
        "leverageFilter": {"minLeverage": "1", "maxLeverage": "25", "leverageStep": "0.01"},
        **extra,
    }


def stock(symbol, launch=OLD, status="Trading", end=0, region="US", kind="stock"):
    return item(symbol, launch, status, end, symbolType=kind, marketRegion=region)


def candle(t):
    """Deterministic five-minute candle as API text; an hour aggregates to `hour_candle`."""
    step = t // FIVE % 12
    open_, close = 100 + step, 101 + step
    return [str(t), f"{open_}.0", f"{close}.50", f"{open_ - 1}.25", f"{close}.00", "2", "60000"]


def hour_candle(t, turnover="720000"):
    return (str(t), "100", "112.5", "99.25", "112", "24", turnover)


class Exchange:
    def __init__(self, market):
        self.market = market
        self.trading = []
        self.closed = []
        self.turnover = defaultdict(lambda: "720000")
        self.missing = set()  # (path tail, symbol, time)
        self.interval = 8 * HOUR
        self.calls = []
        self.edit = lambda path, query, rows: rows

    def get(self, url, timeout):
        u = urlsplit(url)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        tail = u.path.rsplit("/", 1)[1]
        self.calls.append((tail, q))
        rows = self.edit(tail, q, self._rows(tail, u.path, q))
        body = {"retCode": 0, "result": {"category": "linear", "list": rows}}
        return 200, json.dumps(body).encode()

    def _rows(self, tail, path, q):
        if tail == "instruments-info":
            rows = self.closed if q.get("status") == "Closed" else self.trading
            return [r for r in rows if "symbol" not in q or r["symbol"] == q["symbol"]]
        if tail == "risk-limit":
            return [
                {
                    "symbol": q["symbol"],
                    "riskLimitValue": "100000",
                    "maintenanceMargin": "0.01",
                    "maxLeverage": "25",
                }
            ]
        if path.endswith("funding/history"):
            first, last = int(q["startTime"]), int(q["endTime"])
            start = -(-first // self.interval) * self.interval
            return [
                {"symbol": q["symbol"], "fundingRateTimestamp": str(t), "fundingRate": "0.0001"}
                for t in range(start, last + 1, self.interval)[::-1]
                if ("funding", q["symbol"], t) not in self.missing
            ]
        width = HOUR if q["interval"] == "60" else FIVE
        times = range(int(q["start"]), int(q["end"]) + 1, width)[::-1]
        times = [t for t in times if (tail, q["symbol"], t) not in self.missing]
        if tail == "mark-price-kline":
            return [[str(t), "100.5", "101", "100", "100.5"] for t in times]
        if width == HOUR:
            return [list(hour_candle(t, self.turnover[q["symbol"]])) for t in times]
        return [candle(t) for t in times]


def client(exchange, market, symbols=(), attempts=1):
    guard = Guard(exchange, market, symbols)
    policy = RetryPolicy(0, attempts, 0, 1)
    return guard, Client(
        "https://api.bybit.com", transport=guard, policy=policy, sleep=lambda _: None
    )


def table(market, bundle_sha256="b", **rows):
    return {
        "schema": SCHEMA,
        "market": market.name,
        "bundle_sha256": bundle_sha256,
        "checked_at": "2027-01-05T00:00:00Z",
        "covered": [market.segments[0].data[0], market.segments[-1].data[1]],
        "procedure": "synthetic",
        "sources_checked": ["synthetic"],
        "halts": [],
        "splits": [],
        "funding_changes": [],
        "past_contracts": [],
        "no_copies": [],
        "reclassified": [],
        **rows,
    }


def evidence(market=COIN, bundle_sha256="b", **rows):
    return parse_evidence(table(market, bundle_sha256, **rows), market)


class FakeD98:
    """Stands in for the verified dataset: eight-hour funding and matching hours."""

    sha256 = "d98"

    def __init__(self, turnover):
        self.values = turnover
        self.changed = {}
        self.absent = set()

    def turnover(self, contract, start, end):
        return {t: self.values[contract.symbol] for t in range(start, end, HOUR)}

    def candles(self, contract, start, end):
        times = [t for t in range(start, end, HOUR) if t not in self.absent]
        return {t: self.changed.get(t, hour_candle(t)[1:]) for t in times}

    def settlements(self, contract, start, end):
        step = 8 * HOUR
        return list(range(-(-start // step) * step, end, step))
