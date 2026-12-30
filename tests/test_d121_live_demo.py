"""The D121 demo connection against an invented exchange (M2-22e, PR 2). No network, no real key."""

import asyncio
import dataclasses
import json
import socket
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit
from uuid import uuid4

import pytest

pytest.importorskip("numpy")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
try:
    import d121_feed as feeds
    import d121_live as live
    import d121_live_bybit as bybit
    import d121_live_guard as guard
    import d121_live_run as run
    import d121_live_targets as targets
    import d121_rules as rules
finally:
    sys.path.pop(0)

from richletsgo.domain.clock import ManualClock
from richletsgo.exchange.bybit.rest import RestClient, signature
from richletsgo.keystore import ApiCredential, Secret
from richletsgo.notify.bot import BotError

X, Y = "XUSDT", "YUSDT"
MONDAY = 168 * 300
UID = 1234567
HOUR = live.HOUR
CREATE, STOP = "/v5/order/create", "/v5/position/trading-stop"


OPEN_FILE = run.Store.__init__


def quick(self, *args, **more):
    """The real file, without waiting for the disk: that only matters when the power fails."""
    OPEN_FILE(self, *args, **more)
    self.db.execute("pragma synchronous=off")


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    real = socket.socket.connect

    def refuse(self, address, *_):
        if isinstance(address, tuple) and address[0] in ("127.0.0.1", "::1"):
            return real(self, address)  # what the event loop is made of on Windows
        raise AssertionError("this test must not open a connection")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(run.Store, "__init__", quick)
    monkeypatch.setattr(run, "windows_backend", lambda: pytest.fail("no credential is read"))
    monkeypatch.setattr(guard, "LOCK", f"RichLetsGo-test-{uuid4()}")  # never the real one


@pytest.fixture(scope="module", autouse=True)
def loop():
    """One for all, as each one costs Windows a local connection; closed when all is done."""
    global LOOP
    LOOP = asyncio.new_event_loop()
    yield
    LOOP.close()


def wait(work):
    return LOOP.run_until_complete(work)


def text(value):
    return f"{value:f}"


class Fake:
    """Bybit as documented: a one-way isolated account that fills market orders at once."""

    def __init__(self, clock):
        self.clock, self.skew = clock, 0
        self.uid, self.wallet_rights, self.read_only = UID, [], 0
        self.mode, self.idx = "ISOLATED_MARGIN", 0
        self.price = {X: D(100), Y: D(100)}
        self.leverage = {X: D(2), Y: D(2)}
        self.position, self.average = {}, {}
        self.wallet, self.fee = D(250), D("0.001")
        self.orders, self.stops, self.fills, self.log = {}, {}, [], []
        self.outside = {}  # open orders that somebody else has made
        self.fraction, self.seq, self.count = D(1), 0, 0
        self.asked, self.hidden = [], set()
        self.faults, self.hooks = {}, {}
        self.listing = {s: (i, 1000) for i, s in enumerate((X, Y), 7)}
        self.status, self.ends, self.rates = "Trading", 0, {}
        self.rights, self.next = {}, {}
        self.attach, self.watcher = True, None
        self.key, self.secret, self.signed = "key", "secret", []

    # transport

    async def request(self, method, url, headers, body, timeout):
        parts = urlsplit(url)
        params = json.loads(body) if body else dict(parse_qsl(parts.query))
        self.asked.append((method, parts.hostname, parts.path, params))
        if parts.path in self.hooks:
            self.hooks.pop(parts.path)()
        public = "X-BAPI-SIGN" not in headers
        assert parts.hostname == ("api.bybit.com" if public else "api-demo.bybit.com")
        assert public == parts.path.startswith("/v5/market/")
        if not public:
            stamp = headers["X-BAPI-TIMESTAMP"]
            signed = stamp + self.key + headers["X-BAPI-RECV-WINDOW"] + (body or parts.query)
            assert headers["X-BAPI-SIGN"] == signature(self.secret, signed)
            self.signed.append(headers["X-BAPI-SIGN"])
        fault = self.faults.get(parts.path)
        if isinstance(fault, list):
            fault = fault.pop(0) if fault else None
        if fault == "lost":
            raise ConnectionError
        if type(fault) is int:
            return 200, json.dumps({"retCode": fault, "retMsg": "no", "result": {}}).encode()
        result = getattr(self, parts.path.removeprefix("/v5/").replace("/", "_").replace("-", "_"))(
            params
        )
        if fault == "dropped":  # it was carried out, but the answer never came
            raise ConnectionError
        if type(result) is int:
            return 200, json.dumps({"retCode": result, "retMsg": "no", "result": {}}).encode()
        reply = {"retCode": 0, "result": result, "time": self.now()}
        return 200, json.dumps(reply).encode()

    def now(self):
        return int(self.clock.now().timestamp() * 1000) + self.skew

    def paths(self, method="POST"):
        return [p for m, _, p, _ in self.asked if m == method]

    def bodies(self, path):
        return [b for _, _, p, b in self.asked if p == path]

    # what happens on it

    def trade(self, symbol, quantity, order="", link="", price=None, kind="Trade", stop=""):
        price = price or self.price[symbol]
        old, new = self.position.get(symbol, D(0)), self.position.get(symbol, D(0)) + quantity
        if old * quantity < 0:
            part = min(abs(old), abs(quantity)).copy_sign(old)
            self.wallet += part * (price - self.average[symbol])
        paid = abs(quantity) * price * self.fee
        self.wallet -= paid
        if not new:
            self.position.pop(symbol), self.average.pop(symbol)
        else:
            if old * quantity >= 0:
                spent = abs(old) * self.average.get(symbol, D(0)) + abs(quantity) * price
                self.average[symbol] = spent / abs(new)
            elif old * new < 0:
                self.average[symbol] = price
            self.position[symbol] = new
        self.seq += 1
        self.fills.append(
            dict(
                execId=f"e{self.seq}", seq=self.seq, execTime=str(self.now()), symbol=symbol,
                orderId=order, orderLinkId=link, execType=kind, execQty=text(abs(quantity)),
                side="Buy" if quantity > 0 else "Sell", execPrice=text(price), execFee=text(paid),
                stopOrderType=stop, feeCurrency="USDT",
            )
        )  # fmt: skip
        if symbol in self.stops:
            if new:
                self.stops[symbol] |= dict(qty=text(abs(new)), side="Sell" if new > 0 else "Buy")
            else:
                gone = self.stops.pop(symbol)
                self.orders[gone["orderId"]] = gone | dict(orderStatus="Deactivated")

    def protect(self, symbol, price):
        self.count += 1
        net = self.position[symbol]
        old = self.stops.get(symbol, {"orderId": f"s{self.count}"})
        self.stops[symbol] = dict(
            orderId=old["orderId"], orderLinkId="", symbol=symbol, qty=text(abs(net)),
            side="Sell" if net > 0 else "Buy", triggerPrice=price, stopOrderType="StopLoss",
            tpslMode="Full", triggerBy="LastPrice", triggerDirection=2 if net > 0 else 1,
            orderStatus="Untriggered", cumExecQty="0",
        )  # fmt: skip

    def fire(self, symbol, price=None):
        """The stop triggers and closes everything."""
        stop, net = self.stops[symbol], self.position[symbol]
        self.trade(symbol, -net, stop["orderId"], price=price, stop="StopLoss")
        self.orders[stop["orderId"]] |= dict(orderStatus="Filled", cumExecQty=stop["qty"])

    def pay(self, symbol, rate):
        net, price = self.position[symbol], self.price[symbol]
        amount = -net * price * rate
        self.wallet += amount
        self.seq += 1
        self.fills.append(dict(execType="Funding", execId=f"e{self.seq}", execTime=str(self.now())))
        self.log.append(
            dict(
                id=f"f{len(self.log)}", type="SETTLEMENT", symbol=symbol, funding=text(amount),
                side="Buy" if net > 0 else "Sell", feeRate=text(rate if net > 0 else -rate),
                tradePrice=text(price), transactionTime=str(self.now()), change=text(amount),
            )
        )  # fmt: skip

    def move(self, amount):
        self.wallet += amount
        kind = "TRANSFER_IN" if amount > 0 else "TRANSFER_OUT"
        row = dict(id=f"m{len(self.log)}", type=kind, change=text(amount))
        self.log.append(row | dict(transactionTime=str(self.now())))

    # endpoints

    def market_time(self, _):
        return {"timeNano": str(self.now() * 1_000_000)}

    def user_query_api(self, _):
        rights = {"ContractTrade": ["Order", "Position"], "Wallet": self.wallet_rights}
        who = {"userID": self.uid, "readOnly": self.read_only, "apiKey": self.key}
        return who | {"permissions": rights | self.rights}

    def account_info(self, _):
        return {"marginMode": self.mode}

    def account_wallet_balance(self, _):
        used = sum(
            (abs(q) * self.average[s] / self.leverage[s] for s, q in self.position.items()), D(0)
        )
        coin = dict(coin="USDT", walletBalance=text(self.wallet), totalPositionIM=text(used))
        coin |= dict(totalOrderIM="0", locked="0", bonus="0", borrowAmount="0", spotBorrow="0")
        return {"list": [{"accountType": "UNIFIED", "coin": [coin]}]}

    def account_transaction_log(self, p):
        return self.page(p, self.since(p, self.log, "transactionTime"))

    def since(self, p, rows, name):
        assert int(p["endTime"]) - int(p["startTime"]) <= 7 * live.DAY
        return [r for r in rows if int(p["startTime"]) <= int(r[name]) <= int(p["endTime"])][::-1]

    def page(self, p, rows):
        size = int(p["limit"])
        assert size <= 200
        at = int(p.get("cursor") or 0)
        more = str(at + size) if at + size < len(rows) else ""
        return {"list": rows[at : at + size], "nextPageCursor": more}

    def execution_list(self, p):
        assert int(p["limit"]) <= 100
        rows = [r for r in self.fills if r["execId"] not in self.hidden]
        return self.page(p, self.since(p, rows, "execTime"))

    def position_list(self, p):
        symbols = [p["symbol"]] if "symbol" in p else list(self.position)
        rows = []
        for s in symbols:
            net = self.position.get(s, D(0))
            entry, mark = self.average.get(s, D(0)), self.price[s]
            end = entry * (1 - (1 / self.leverage[s] - D("0.01"))) if net > 0 else entry * D("1.49")
            rows.append(
                dict(
                    symbol=s, positionIdx=self.idx, size=text(abs(net)), avgPrice=text(entry),
                    side="Buy" if net > 0 else "Sell" if net else "", markPrice=text(mark),
                    liqPrice=text(end) if net else "", unrealisedPnl=text(net * (mark - entry)),
                    leverage=text(self.leverage[s]), positionStatus="Normal",
                )
            )  # fmt: skip
            if "symbol" in p:  # seen on the demo account
                rows.append(dict(symbol=s, positionIdx=0, size="0", side="", positionStatus=""))
        return self.page(p, rows)

    def order_create(self, p):
        link, symbol = p["orderLinkId"], p["symbol"]
        assert p["positionIdx"] == 0 and p["orderType"] == "Market" and len(link) <= 36
        if any(o.get("orderLinkId") == link for o in self.orders.values()):
            return 110072
        size = D(p["qty"]) if p["side"] == "Buy" else -D(p["qty"])
        net = self.position.get(symbol, D(0))
        if p.get("reduceOnly"):
            assert "stopLoss" not in p
            if net * size >= 0:
                return 110017
            size = min(abs(size), abs(net)).copy_sign(size)
        else:
            assert (p["tpslMode"], p["slTriggerBy"]) == ("Full", "LastPrice") and p["stopLoss"]
        self.count += 1
        name, done = f"o{self.count}", size * self.fraction
        self.orders[name] = dict(
            orderId=name, orderLinkId=link, symbol=symbol, qty=p["qty"], side=p["side"],
            orderStatus="Filled" if self.fraction == 1 else "PartiallyFilledCanceled" if done
            else "Cancelled", cumExecQty=text(abs(done)),
        )  # fmt: skip
        if done:
            self.trade(symbol, done, name, link)
            if "stopLoss" in p and self.attach:
                self.protect(symbol, p["stopLoss"])
        return {"orderId": name, "orderLinkId": link}

    def position_trading_stop(self, p):
        assert (p["tpslMode"], p["slTriggerBy"], p["positionIdx"]) == ("Full", "LastPrice", 0)
        if p["symbol"] not in self.position:
            return 10001
        if self.stops.get(p["symbol"], {}).get("triggerPrice") == p["stopLoss"]:
            return 34040
        self.protect(p["symbol"], p["stopLoss"])
        return {}

    def order_realtime(self, p):
        if "settleCoin" in p:
            others = [] if p.get("orderFilter") == "StopOrder" else list(self.outside.values())
            return self.page(p, list(self.stops.values()) + others)
        return {"list": []}  # what is over is not kept here after a restart of the exchange

    def order_history(self, p):
        key = "orderId" if "orderId" in p else "orderLinkId"
        rows = [o for o in self.orders.values() if o[key] == p[key] and p[key] not in self.hidden]
        dead = ("Cancelled", "Rejected", "Deactivated")
        named = p.get("orderStatus", "").split(",")
        return self.page(
            p, [o for o in rows if o["orderStatus"] in named or o["orderStatus"] not in dead]
        )

    def market_instruments_info(self, p):
        number, launch = self.listing[p["symbol"]]
        lot = dict(qtyStep="0.1", minOrderQty="0.1", minNotionalValue="5", maxMktOrderQty="1000")
        row = dict(symbol=p["symbol"], symbolId=number, launchTime=str(launch), lotSizeFilter=lot)
        row |= dict(
            status=self.status, deliveryTime=str(self.ends), priceFilter={"tickSize": "0.01"}
        )
        return {"list": [row]}

    def market_risk_limit(self, p):
        tiers = [("200", "0.005"), ("100000", "0.01"), ("900000", "0.05")]
        return {
            "list": [
                dict(symbol=p["symbol"], riskLimitValue=v, maintenanceMargin=m) for v, m in tiers
            ]
        }

    def market_tickers(self, p):
        price = text(self.price[p["symbol"]])
        row = dict(symbol=p["symbol"], lastPrice=price, markPrice=price)
        return {"list": [row | self.next.get(p["symbol"], {})]}

    def market_funding_history(self, p):
        at = int(p["endTime"])
        rate = self.rates.get((p["symbol"], at))
        rows = [] if rate is None else [dict(fundingRate=text(rate), fundingRateTimestamp=str(at))]
        return {"list": rows}

    def market_mark_price_kline(self, p):
        return {"list": [[p["start"], text(self.price[p["symbol"]]), "1", "1", "1"]]}


LIMITS = dict(
    exposure="3", leverage="2", distance="0.2", buffer="0.5", daily="0.9", daily_basis="initial",
    fall="0.9", on_fall="keep", outage=None, shares=None, rest=None, fee="0.001", quote_age=5000,
    tolerance="0.000001",
)  # fmt: skip


def written(folder, **change):
    """A configuration for tests only; none of its values is an operating value."""
    limits = {**LIMITS, **change.pop("limits", {})}
    body = dict(
        account=str(UID), capital="250", rounding="0.000001", decision="TEST", limits=limits,
        telegram_chat=None, status="paper.json", inputs="inputs.sqlite", data="demo",
    )  # fmt: skip
    path = folder / "config.json"
    path.write_text(json.dumps({**body, **change}), "utf-8")
    return path


STRAY = dict(orderId="s", symbol=Y, qty="1", side="Sell", orderStatus="Untriggered")


class Rig:
    def __init__(self, folder, **change):
        store = feeds.Store(folder / "inputs.sqlite")
        store.bind(feeds.Identity("registered", "abc", MONDAY, "pool", "key"))
        store.db.close()
        self.config = run.read_config(written(folder, **change))
        self.config.data.mkdir()
        self.path = self.config.data / "desk.sqlite"
        self.clock = ManualClock(datetime.fromtimestamp(0, UTC))
        self.to(MONDAY - 1, 0)
        self.fake = Fake(self.clock)
        self.store = run.Store(self.path, self.config.account)
        self.exchange = self.reach()
        wait(run.begin(self.config, self.store, self.exchange))
        run.activate(self.config, self.store, self.config.fingerprint()[:12])
        self.wanted, self.others = targets.Missing("nothing yet"), lambda: ""
        self.to(MONDAY, 30 * 60_000)
        self.start()
        self.to(MONDAY + 1, 30_000)

    def reach(self):
        key, secret = Secret(self.fake.key), Secret(self.fake.secret)
        secret = ApiCredential(key, secret, self.clock.now())

        async def sleep(_):
            raise AssertionError("nothing is repeated by the transport")

        rest = RestClient(bybit.settings(), secret, self.clock, self.fake, sleep)
        known = {
            s: feeds.Contract(s, i, at, 0, "", 8, 0, 0)
            for s, (i, at) in {X: (7, 1000), Y: (8, 1000)}.items()
        }
        return bybit.Exchange(rest, str(UID), known)

    def start(self):
        """The program starts, also again after it was killed."""
        self.store = run.Store(self.path, self.config.account)
        self.exchange = self.reach()
        watcher = run.Watcher(self.exchange.rest)
        watcher.up = True
        self.fake.watcher = watcher
        self.runner = run.Runner(
            self.config, self.store, self.exchange, watcher, lambda _: self.wanted, self.others
        )

    def to(self, hour, more=0):
        self.clock.set(datetime.fromtimestamp((live.hour_ms(hour) + more) / 1000, UTC))

    def later(self, ms):
        self.clock.advance(timedelta(milliseconds=ms))

    @property
    def desk(self):
        return self.runner.desk

    def goal(self, r=None, d=None):
        hour = feeds.hour_of(self.fake.now())
        week = targets.week_of(hour)
        self.wanted = targets.Targets(hour, week, r or {}, d or {}, "abc")

    def next(self, **goals):
        """The next hour with its own targets: a plan is made once an hour. R keeps what it has."""
        goals = {"r": dict.fromkeys(self.desk.books.side["R"].quantity, 0.5)} | goals
        self.to(feeds.hour_of(self.fake.now()) + 1, 30_000)
        self.goal(**goals)

    def tick(self, times=1, every=1000):
        for _ in range(times):
            wait(self.runner.tick())
            self.later(every)

    def held(self, symbol=X):
        return tuple(self.desk.books.held(s, symbol) for s in "RD")

    def alerts(self):
        return [t for (t,) in self.store.db.execute("select text from alerts order by id")]

    def answers(self):
        return dict(self.store.db.execute("select id, answer from sent"))

    def quiet(self):
        """Nothing is open or wrong any more."""
        assert not self.desk.pending() and not self.desk.state.watch
        assert not self.desk.trouble and not self.desk.state.strange


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


def entered(rig, **goals):
    rig.goal(**(goals or dict(r={X: 0.5})))
    rig.tick(5)
    rig.quiet()
    return rig


# --- the ordinary way -----------------------------------------------------------------------


def test_an_entry_goes_out_once_with_its_stop_and_both_books_match(rig):
    entered(rig, r={X: 0.5}, d={X: 0.2, Y: -0.3})
    orders = rig.fake.bodies(CREATE)
    assert len(orders) == 3 and len({o["orderLinkId"] for o in orders}) == 3
    assert all(o["stopLoss"] in ("80", "120") or D(o["stopLoss"]) for o in orders)
    r, d = rig.held()
    assert r > 0 and d > 0 and rig.fake.position[X] == r + d and rig.held(Y)[1] < 0
    assert rig.fake.position[Y] == rig.held(Y)[1]
    assert set(rig.answers().values()) == {"sent"} and not rig.alerts()
    rig.tick(20, 5000)
    assert len(rig.fake.bodies(CREATE)) == 3  # nothing is sent twice


def test_every_request_that_changes_something_goes_to_the_demo_account(rig):
    entered(rig)
    hosts = {h for m, h, _, _ in rig.fake.asked if m == "POST"}
    assert hosts == {"api-demo.bybit.com"}
    assert set(rig.fake.paths()) <= {CREATE, STOP}


def test_there_is_no_way_to_another_address():
    good = bybit.settings()
    for change in (dict(rest_url="https://api.bybit.com"), dict(rest_url="https://x.test")):
        with pytest.raises(ValueError):
            RestClient(dataclasses.replace(good, **change), None, None, None, None)
    assert bybit.ENV == "d" and bybit.KEY == "richletsgo/bybit-demo"


def test_the_books_follow_fees_funding_and_deposits(rig):
    entered(rig, r={X: 0.5}, d={X: 0.2})
    rig.fake.price[X] = D(110)
    rig.fake.move(D(40))
    rig.tick(2)
    rig.to(MONDAY + 2, 1000)
    rig.fake.rates[X, live.hour_ms(MONDAY + 2)] = D("0.0001")  # published for everybody
    rig.fake.pay(X, D("0.0001"))
    rig.goal(r={X: 0.5}, d={X: 0.2})
    rig.tick(3)
    rig.quiet()
    books = rig.desk.books
    assert books.wallet() == rig.fake.wallet - 40
    assert all(books.side[s].funding < 0 for s in "RD")
    rig.fake.move(D(-15))
    rig.tick(2)
    rig.quiet()


@pytest.mark.parametrize("rate", ["0.0003", "-0.0003"])
def test_a_short_position_reads_its_rate_the_right_way(rig, rate):
    entered(rig, d={X: -0.4})
    rig.to(MONDAY + 2, 1000)
    rig.fake.pay(X, D(rate))
    rig.goal(d={X: -0.4})
    rig.tick(2)
    rig.quiet()
    assert (rig.desk.books.side["D"].funding > 0) == (D(rate) > 0)


def test_holdings_that_cancel_out_still_pay_each_other(rig):
    entered(rig, r={X: 0.4}, d={X: -0.4})
    assert not rig.fake.position and rig.held()[0] == -rig.held()[1] != 0
    at = live.hour_ms(MONDAY + 2)
    rig.fake.rates[X, at] = D("0.001")
    rig.to(MONDAY + 2, 20_000)
    rig.goal(r={X: 0.4}, d={X: -0.4})
    rig.tick(3)
    r, d = (rig.desk.books.side[s].funding for s in "RD")
    assert r == -d < 0
    rig.start()
    rig.tick(2)
    assert rig.desk.books.side["R"].funding == r  # once
    assert rig.runner.link.rated == MONDAY + 2


@pytest.mark.parametrize("late", [60_000, 599_000])
def test_a_settlement_that_is_published_late_is_waited_for(rig, late):
    entered(rig, r={X: 0.4}, d={X: -0.4})
    at = live.hour_ms(MONDAY + 2)
    rig.to(MONDAY + 2, late)
    rig.tick()
    assert not rig.desk.books.side["R"].funding and list(rig.runner.link.owed) == [f"{X}@{at}"]
    rig.fake.rates[X, at] = D("0.001")
    rig.tick()
    assert rig.desk.books.side["R"].funding


def test_a_real_position_is_only_settled_by_the_account_itself(rig):
    entered(rig)
    rig.to(MONDAY + 2, 20_000)
    rig.fake.rates[X, live.hour_ms(MONDAY + 2)] = D("0.001")
    rig.tick(2)
    assert not rig.desk.books.side["R"].funding
    rig.quiet()


def test_an_hour_without_a_settlement_is_closed_in_the_end(rig):
    entered(rig, r={X: 0.4}, d={X: -0.4})
    rig.to(MONDAY + 2, 601_000)
    rig.tick()
    assert rig.runner.link.rated == MONDAY + 2 and not rig.desk.books.side["R"].funding
    assert not rig.runner.link.owed


def test_long_lists_are_read_to_the_end(rig):
    entered(rig)
    for _ in range(130):
        rig.fake.move(D(1))
    rig.tick(2)
    rig.quiet()
    assert len(rig.runner.link.moved) == 130


# --- answers that are missing or wrong ------------------------------------------------------


@pytest.mark.parametrize("restart", [False, True])
def test_a_lost_answer_is_looked_up_and_never_sent_again(rig, restart):
    rig.fake.faults[CREATE] = ["dropped"]
    rig.goal(r={X: 0.5}, d={Y: 0.3})
    rig.tick()
    (name,) = [o["orderLinkId"] for o in rig.fake.bodies(CREATE)]
    assert rig.desk.state.orders[name].lost
    if restart:
        rig.start()
    rig.tick(4)
    rig.quiet()
    sent = [o["orderLinkId"] for o in rig.fake.bodies(CREATE)]
    assert sent.count(name) == 1
    assert len(sent) == (1 if restart else 2)  # no new risk in the hour of a restart


def test_an_order_that_is_never_shown_blocks_until_the_user_has_looked(rig):
    rig.fake.faults[CREATE] = ["lost"]
    rig.goal(r={X: 0.5}, d={Y: 0.3})
    rig.tick(40, 5000)
    (order,) = rig.desk.pending()
    assert order.lost and len(rig.fake.bodies(CREATE)) == 1
    rig.start()
    rig.to(MONDAY + 2, 30_000)
    rig.goal(r={X: 0.5}, d={Y: 0.3})
    rig.tick(3)
    assert len(rig.fake.bodies(CREATE)) == 1  # time alone explains nothing
    rig.store.wish(f"absent {order.id}", 0)
    rig.tick(3)
    assert not rig.desk.pending() and len(rig.fake.bodies(CREATE)) == 2


def test_an_order_that_exists_cannot_be_called_absent(rig):
    rig.fake.faults[CREATE] = ["dropped"]
    rig.goal(r={X: 0.5})
    rig.tick()
    (order,) = rig.desk.pending()
    rig.store.wish(f"absent {order.id}", 0)
    look = wait(rig.exchange.look(rig.runner.link.begun))
    wait(rig.runner._wishes(look))
    assert rig.desk.pending() == [order]
    rig.tick(2)
    rig.quiet()
    rig.store.wish("absent other", 0)
    rig.store.wish("sell everything", 0)
    rig.tick()
    found = [a for (a,) in rig.store.db.execute("select answer from wishes order by id")]
    assert found == [
        "the exchange does show this order",
        "this order is not unexplained",
        "not understood",
    ]


def test_an_accepted_order_that_is_not_shown_becomes_unexplained(rig):
    rig.goal(r={X: 0.5})
    rig.fake.hidden |= {"dR", f"dR-{MONDAY + 1}-0-{X}", "e1"}
    rig.tick(2)
    assert not rig.desk.pending()[0].lost  # it may still be on its way
    rig.store.wish(f"absent {rig.desk.pending()[0].id}", 0)
    rig.tick()
    assert len(rig.desk.pending()) == 1  # and nobody can call it absent yet
    rig.tick(4, 4000)
    assert rig.desk.pending()[0].lost
    rig.fake.hidden.clear()
    rig.tick(2)
    rig.quiet()


def test_a_refused_order_was_not_filled(rig):
    rig.fake.faults[CREATE] = [110007]
    rig.goal(r={X: 0.5})
    rig.tick(3)
    rig.quiet()
    assert not rig.fake.position and set(rig.answers().values()) == {"refused"}


def test_a_duplicate_number_is_looked_up_like_a_lost_answer(rig):
    rig.fake.faults[CREATE] = [110072]
    rig.goal(r={X: 0.5})
    rig.tick()
    assert rig.desk.pending()[0].lost


def test_an_order_that_was_cancelled_unfilled_is_found(rig):
    rig.fake.fraction = D(0)
    rig.goal(r={X: 0.5})
    rig.tick(4)
    rig.quiet()
    assert len(rig.fake.bodies(CREATE)) == 1 and not rig.fake.position


def test_an_order_that_is_still_open_is_waited_for(rig):
    real = rig.fake.order_create

    def slow(p):
        out = real(p)
        rig.fake.orders[out["orderId"]] |= dict(orderStatus="New", cumExecQty="0")
        return out

    rig.fake.order_create = slow
    rig.goal(r={X: 0.5}, d={Y: 0.3})
    rig.tick(20)
    (order,) = rig.desk.pending()
    assert not order.lost and len(rig.fake.bodies(CREATE)) == 1
    rig.fake.order_create = real
    row = next(iter(rig.fake.orders.values()))
    row |= dict(orderStatus="Filled", cumExecQty=row["qty"])
    rig.tick(4)
    rig.quiet()


@pytest.mark.parametrize(
    "wrong", [{"orderLinkId": "other"}, {"symbol": Y}, {"qty": "0.7"}, {"side": "Sell"}]
)
def test_an_answer_about_another_order_explains_nothing(rig, wrong):
    rig.fake.faults[CREATE] = ["dropped"]
    rig.goal(r={X: 0.5})
    rig.tick()
    good = rig.fake.order_history

    def other(p):
        page = good(p)
        return page | {"list": [row | wrong for row in page["list"]]}

    rig.fake.order_history = other
    rig.tick(3)
    assert rig.desk.pending()[0].final is None
    rig.fake.order_history = good
    rig.tick(3)
    rig.quiet()


@pytest.mark.parametrize(
    "reply", [{}, {"orderId": "", "orderLinkId": ""}, {"orderId": "o1", "orderLinkId": "other"}]
)
def test_an_unclear_receipt_is_not_a_receipt(rig, reply):
    real = rig.fake.order_create
    rig.fake.order_create = lambda p: (real(p), reply)[1]
    rig.goal(r={X: 0.5})
    rig.tick()
    assert rig.desk.pending()[0].lost
    rig.tick(3)
    rig.quiet()


def test_nothing_grows_without_a_stop_and_an_equal_stop_is_fine(rig):
    entered(rig)
    count = len(rig.fake.paths())
    bare = live.Send("dR-1-0-X", X, D(1), False, None)
    assert wait(rig.exchange.send(bare)) == bybit.REFUSED
    assert len(rig.fake.paths()) == count
    same = live.SetStop(X, D(rig.fake.stops[X]["triggerPrice"]))
    assert wait(rig.exchange.set_stop(same)) == bybit.SAME


def test_an_order_that_was_planned_but_never_left_is_over_after_a_restart(rig):
    entered(rig)
    order = live.Order("dA-1-0-YUSDT", Y, D(-1), "emergency")
    rig.desk.state.orders[order.id] = order
    rig.runner._save()
    rig.start()
    assert not rig.desk.pending()


def test_a_partly_filled_order_is_not_chased(rig):
    rig.fake.fraction = D("0.5")
    rig.goal(r={X: 0.4})
    rig.tick(5)
    rig.quiet()
    assert rig.held()[0] == rig.fake.position[X] and len(rig.fake.bodies(CREATE)) == 1


@pytest.mark.parametrize(
    "path",
    ["/v5/position/list", "/v5/account/wallet-balance", "/v5/execution/list",
     "/v5/order/realtime", "/v5/account/transaction-log", "/v5/account/info"],
)  # fmt: skip
def test_an_account_that_does_not_answer_is_never_taken_for_empty(rig, path):
    entered(rig)
    before = rig.held()
    rig.fake.faults[path] = "lost"
    rig.next(d={Y: 0.5})
    rig.tick(3)
    assert rig.held() == before and len(rig.fake.bodies(CREATE)) == 1
    assert "the account did not answer" in rig.alerts()
    del rig.fake.faults[path]
    rig.tick(3)
    rig.quiet()
    assert len(rig.fake.bodies(CREATE)) == 2  # and with an answer it does go


def test_a_change_during_the_look_is_read_again(rig):
    entered(rig)
    rig.fake.hooks["/v5/execution/list"] = lambda: rig.fake.fire(X)
    rig.tick()
    assert rig.held() == (0, 0) and not rig.desk.trouble
    assert len(rig.desk.journal.stops()) == 1


def test_a_trade_that_leaves_the_balance_alone_is_noticed_too(rig):
    entered(rig)
    rig.fake.fee = D(0)
    rig.fake.hooks["/v5/account/info"] = lambda: rig.fake.fire(X)  # after the trades were read
    rig.tick()
    assert rig.held() == (0, 0) and not rig.desk.trouble and not rig.alerts()


def test_an_account_that_never_holds_still_is_unknown(rig):
    entered(rig)

    def restless():
        rig.fake.move(D(1))
        rig.fake.hooks["/v5/account/info"] = restless  # after the log was read

    restless()
    rig.tick()
    assert "the account did not answer" in rig.alerts()


@pytest.mark.parametrize(
    "field, value",
    [("size", ""), ("size", 0.6), ("avgPrice", "NaN"), ("side", "None"), ("markPrice", None)],
)
def test_a_damaged_position_is_unknown_and_not_zero(rig, field, value, monkeypatch):
    entered(rig)
    good = rig.fake.position_list

    def damaged(p):
        page = good(p)
        page["list"][0][field] = value
        return page

    monkeypatch.setattr(rig.fake, "position_list", damaged)
    rig.next(d={Y: 0.3})
    rig.tick(2)
    assert len(rig.fake.bodies(CREATE)) == 1 and rig.held()[0] == rig.fake.position[X]


# --- right before an order leaves -----------------------------------------------------------


def before_sending(rig, change):
    """Let something change after the look, just before the last questions are answered."""
    rig.fake.hooks["/v5/user/query-api"] = change


@pytest.mark.parametrize(
    "change, why",
    [
        (lambda f: setattr(f, "uid", 999), "another account"),
        (lambda f: setattr(f, "wallet_rights", ["Withdraw"]), "another account"),
        (lambda f: setattr(f, "wallet_rights", ["AccountTransfer"]), "another account"),
        (lambda f: setattr(f, "read_only", 1), "another account"),
        (lambda f: f.faults.update({"/v5/user/query-api": "lost"}), "proven again"),
        (lambda f: f.leverage.update({X: D(3)}), "leverage"),
        (lambda f: f.trade(X, D(1), "app"), "position has changed"),
        (lambda f: f.faults.update({"/v5/position/list": "lost"}), "could not be read"),
        (lambda f: setattr(f.watcher, "up", False), "stream has failed"),
        (lambda f: f.clock.advance(timedelta(milliseconds=5001)), "too old"),
    ],
)
def test_the_last_questions_can_still_stop_an_order(rig, change, why):
    rig.tick()
    before_sending(rig, lambda: change(rig.fake))
    rig.goal(r={X: 0.5})
    rig.tick()
    assert not rig.fake.bodies(CREATE) and not rig.desk.pending()
    assert any(why in a for a in rig.alerts()), rig.alerts()


@pytest.mark.parametrize("early, sent", [(1, 1), (0, 0), (-1, 0)])
def test_new_risk_leaves_only_inside_the_window(rig, early, sent):
    rig.tick()
    end = live.hour_ms(MONDAY + 1) + live.WINDOW
    rig.clock.set(datetime.fromtimestamp((end - 1000) / 1000, UTC))
    at = datetime.fromtimestamp(0, UTC) + timedelta(milliseconds=end - early)
    before_sending(rig, lambda: rig.clock.set(at))
    rig.goal(r={X: 0.5})
    rig.tick()
    assert len(rig.fake.bodies(CREATE)) == sent


def test_nothing_new_without_the_stream_or_the_right_time(rig):
    rig.runner.watcher.up = False
    rig.goal(r={X: 0.5})
    rig.tick(3)
    assert not rig.fake.bodies(CREATE)
    rig.tick(65)
    assert "the private stream is down" in rig.alerts()
    rig.runner.watcher.up = True
    rig.fake.skew = 1500
    rig.runner.clocked = 0
    rig.tick(3)
    assert not rig.fake.bodies(CREATE)
    rig.fake.skew = 200
    rig.runner.clocked = 0
    rig.goal(r={X: 0.5})
    rig.tick(3)
    assert len(rig.fake.bodies(CREATE)) == 1


@pytest.mark.parametrize(
    "change",
    [
        lambda f: f.listing.update({X: (99, 1000)}),  # the name was listed again
        lambda f: f.listing.update({X: (7, 2000)}),
        lambda f: setattr(f, "status", "Closed"),
        lambda f: setattr(f, "ends", 2_000_000_000_000),
        lambda f: setattr(f, "mode", "REGULAR_MARGIN"),
        lambda f: f.leverage.update({X: D(5)}),
        lambda f: f.faults.update({"/v5/market/instruments-info": "lost"}),
        lambda f: f.faults.update({"/v5/market/tickers": "lost"}),
        lambda f: setattr(f, "idx", 1),
        lambda f: f.price.update({X: D(0)}),
    ],
)
def test_a_contract_or_account_that_is_not_the_agreed_one_gets_no_order(rig, change):
    change(rig.fake)
    rig.goal(r={X: 0.5})
    rig.tick(3)
    assert not rig.fake.bodies(CREATE)


def test_old_limits_of_a_contract_start_nothing_new(rig):
    entered(rig, d={X: 0.5})
    rig.fake.faults["/v5/market/instruments-info"] = "lost"
    rig.next(d={X: 1.0})
    rig.tick(3)
    assert len(rig.fake.bodies(CREATE)) == 1
    del rig.fake.faults["/v5/market/instruments-info"]
    rig.next(d={X: 1.0})
    rig.tick(3)
    assert len(rig.fake.bodies(CREATE)) == 2


def test_a_hedged_account_is_noticed(rig):
    entered(rig)
    rig.fake.idx = 1
    rig.tick()
    assert "the account is not one-way and isolated" in rig.desk.halts("R")


def test_the_free_margin_is_what_the_exchange_documents(rig):
    entered(rig)
    (_, size), (_, entry) = *rig.fake.position.items(), *rig.fake.average.items()
    look = wait(rig.exchange.look(rig.runner.link.known))
    assert look.holdings.available == rig.fake.wallet - size * entry / 2
    good = rig.fake.account_wallet_balance
    for field, value, free in (("totalOrderIM", "", None), ("bonus", "3", True)):

        def changed(p, field=field, value=value):
            page = good(p)
            page["list"][0]["coin"][0][field] = value
            return page

        rig.fake.account_wallet_balance = changed
        found = wait(rig.exchange.look(rig.runner.link.known)).holdings.available
        assert found == (look.holdings.available - 3 if free else None)
    for field in ("borrowAmount", "spotBorrow"):

        def borrowed(p, field=field):
            page = good(p)
            page["list"][0]["coin"][0][field] = "1"
            return page

        rig.fake.account_wallet_balance = borrowed
        with pytest.raises(bybit.Unclear):
            wait(rig.exchange.look(rig.runner.link.known))


def test_two_answers_about_one_contract_are_no_answer(rig, monkeypatch):
    entered(rig)
    good = rig.fake.position_list

    def twice(p):
        page = good(p)
        return page | {"list": page["list"][:1] * 2}

    monkeypatch.setattr(rig.fake, "position_list", twice)
    for call in (rig.exchange.look(rig.runner.link.known), rig.exchange.holding(X)):
        with pytest.raises(bybit.Unclear):
            wait(call)


def test_an_answer_that_is_no_text_is_not_a_number(rig):
    for value in (None, 1, 0, True, "", "NaN", "x"):
        with pytest.raises((ValueError, ArithmeticError)):
            bybit.number(value)
    assert bybit.number("0") == 0


def test_times_are_those_of_the_exchange(rig):
    rig.fake.skew = 700
    rig.runner.clocked = 0
    rig.tick(1, 0)
    assert rig.exchange.now() == rig.fake.now() and rig.exchange.in_time
    assert rig.runner.link.known == rig.fake.now() - run.LAG


def test_the_risk_tier_has_to_hold_the_largest_position(rig):
    entered(rig)
    assert rig.runner.contracts[X][1].mmr == D("0.01")  # not the first one, which ends at 200


# --- protection -----------------------------------------------------------------------------


def test_a_missing_stop_is_asked_for_and_then_the_position_is_sold(rig):
    rig.fake.attach = False
    rig.fake.faults[STOP] = 10001
    rig.goal(r={X: 0.5})
    rig.tick(25)
    assert rig.fake.position and rig.fake.bodies(STOP)
    rig.tick(12)
    assert not rig.fake.position and rig.held() == (0, 0)
    last = rig.fake.bodies(CREATE)[-1]
    assert last["reduceOnly"] is True and last["orderLinkId"].startswith("dA-")


def test_a_stop_change_that_worked_ends_the_doubt(rig):
    rig.fake.attach = False
    rig.goal(r={X: 0.5})
    rig.tick(4)
    rig.quiet()
    assert len(rig.fake.bodies(STOP)) == 1 and D(rig.fake.stops[X]["triggerPrice"]) == 80


def test_an_unanswered_stop_change_is_looked_up_before_the_next_one(rig):
    rig.fake.attach = False
    rig.fake.faults[STOP] = "lost"
    rig.goal(r={X: 0.5})
    rig.tick(10)
    assert len(rig.fake.bodies(STOP)) == 1  # nobody knows yet, so it is not asked again
    rig.start()
    assert X in rig.runner.link.unsure  # also after a restart
    rig.tick(8)
    assert len(rig.fake.bodies(STOP)) == 2


def test_an_unanswered_stop_change_that_did_arrive_is_enough(rig):
    rig.fake.attach = False
    rig.fake.faults[STOP] = ["dropped"]
    rig.goal(r={X: 0.5})
    rig.tick(4)
    rig.quiet()
    assert len(rig.fake.bodies(STOP)) == 1


@pytest.mark.parametrize("status", ["Triggered", "Deactivated"])
def test_a_stop_that_is_no_longer_waiting_protects_nothing(rig, status):
    entered(rig)
    rig.fake.stops[X]["orderStatus"] = status
    rig.tick()
    assert X in rig.desk.state.watch


@pytest.mark.parametrize("silent", ["/v5/user/query-api", "/v5/position/list"])
def test_a_proven_account_that_falls_silent_is_still_protected(rig, silent):
    entered(rig)
    rig.fake.faults[silent] = "lost"
    if silent == "/v5/user/query-api":
        rig.fake.stops.clear()
        rig.fake.faults[STOP] = 10001
    rig.tick(33)
    assert not rig.fake.position
    assert rig.fake.bodies(CREATE)[-1]["reduceOnly"] is True


def test_nothing_is_sent_to_an_account_that_was_never_proven(rig):
    entered(rig)
    rig.fake.stops.clear()
    rig.fake.faults["/v5/user/query-api"] = "lost"
    count = len(rig.fake.paths())
    rig.start()
    rig.tick(70)
    assert len(rig.fake.paths()) == count and "the account cannot be proven" in rig.alerts()
    assert not any("was not sent" in a for a in rig.alerts())  # it was not even decided


def test_what_another_account_did_is_not_booked(rig):
    entered(rig)
    fills, known = dict(rig.desk.journal.fills), rig.runner.link.known
    rig.fake.uid = 999
    rig.start()
    rig.fake.trade(X, D(1), "s1", stop="StopLoss")
    rig.tick(3)
    assert rig.desk.journal.fills == fills and rig.runner.link.known == known
    assert any("another account" in a for a in rig.alerts())


def test_a_key_that_changes_accounts_gets_nothing_more(rig):
    entered(rig)
    rig.fake.stops.clear()
    rig.fake.uid = 999
    count = len(rig.fake.paths())
    rig.tick(40)
    assert len(rig.fake.paths()) == count


def test_a_fired_stop_closes_both_books_and_locks_the_contract(rig):
    entered(rig, r={X: 0.5}, d={X: 0.2})
    rig.fake.fire(X, D(79))
    rig.tick(3)
    rig.quiet()
    assert rig.held() == (0, 0) and rig.desk.books.wallet() == rig.fake.wallet
    assert rig.desk.locked_until(X) == live.hour_ms(MONDAY + 169)
    rig.to(MONDAY + 2, 30_000)
    rig.goal(r={X: 0.5}, d={X: 0.2})
    rig.tick(3)
    assert not rig.fake.position


@pytest.mark.parametrize("ours", [True, False, "Partial"])
def test_a_stop_nobody_had_seen_is_ours_only_at_a_price_we_asked_for(rig, ours):
    rig.goal(r={X: 0.5})
    real = rig.fake.order_create

    def at_once(p):
        out = real(p)
        if ours is False:
            rig.fake.protect(X, "95")
        elif ours == "Partial":
            rig.fake.stops[X]["tpslMode"] = "Partial"
        rig.fake.fire(X)
        return out

    rig.fake.order_create = at_once
    rig.tick(3)
    assert not rig.fake.position
    assert bool(rig.desk.state.strange) == (ours is not True)
    assert (rig.held() == (0, 0)) == (ours is True)


@pytest.mark.parametrize("kind", ["Trade", "AdlTrade", "BustTrade"])
def test_a_trade_that_is_not_ours_is_never_shared_out(rig, kind):
    entered(rig)
    held = rig.held()
    ours = next(iter(rig.desk.state.orders))
    link = "" if kind == "Trade" else ours  # a forced trade is not ours, whatever it names
    rig.fake.trade(X, D("-0.1"), "app", link, kind=kind)
    owner = bybit.fill_of(rig.fake.fills[-1]).order
    assert owner == ("app" if kind == "Trade" else f"{kind}:{rig.fake.fills[-1]['execId']}")
    rig.next(d={Y: 0.3})
    rig.tick(3)
    assert rig.held() == held and rig.desk.state.strange
    assert len(rig.fake.bodies(CREATE)) == 1


# --- the file -------------------------------------------------------------------------------


def test_an_order_is_saved_before_it_leaves(rig):
    real = rig.fake.order_create

    def look_first(p):
        with sqlite3.connect(rig.path) as db:
            body = dict(db.execute("select name, body from kept"))
            assert p["orderLinkId"] in body["desk"] and p["orderLinkId"] in body["link"]
            assert db.execute("select id from sent").fetchall()
        return real(p)

    rig.fake.order_create = look_first
    entered(rig)


@pytest.mark.parametrize("arrived", [True, False])
def test_the_program_dies_while_an_order_leaves(rig, arrived):
    real = rig.fake.order_create

    class Killed(BaseException):
        pass

    def die(p):
        if arrived:
            real(p)
        raise Killed

    rig.fake.order_create = die
    rig.goal(r={X: 0.5})
    with pytest.raises(Killed):
        rig.tick()
    rig.fake.order_create = real
    rig.start()
    rig.tick(4)
    assert len(rig.fake.bodies(CREATE)) == 1
    if arrived:
        rig.quiet()
        assert rig.held()[0] == rig.fake.position[X] > 0
    else:
        assert rig.desk.pending()[0].lost


def test_without_the_file_only_protection_leaves(rig, monkeypatch):
    entered(rig)

    def full(*_):
        raise sqlite3.OperationalError("disk is full")

    monkeypatch.setattr(rig.store, "save", full)
    monkeypatch.setattr(rig.store, "alert", full)
    rig.next(d={Y: 0.3})
    rig.tick(2)
    assert len(rig.fake.bodies(CREATE)) == 1
    rig.fake.stops.clear()
    rig.fake.faults[STOP] = 10001
    rig.tick(33)
    assert not rig.fake.position


def test_a_desk_that_stops_still_protects(rig, monkeypatch):
    entered(rig)
    rig.fake.stops.clear()

    def stop():
        raise rules.Hold("something contradicts itself")

    monkeypatch.setattr(rig.desk, "_trade", stop)
    rig.tick(3)
    assert rig.fake.stops and any("the desk stopped" in a for a in rig.alerts())


def test_the_file_belongs_to_one_account(rig):
    with pytest.raises(SystemExit):
        run.Store(rig.path, "42")


def test_only_one_program_runs(tmp_path):
    with run.alone(tmp_path), pytest.raises(SystemExit), run.alone(tmp_path):
        pass
    with run.alone(tmp_path):
        pass


def test_a_week_without_the_program_leaves_a_gap_and_no_new_risk(rig):
    entered(rig)
    rig.to(MONDAY + 1 + 170, 30_000)
    rig.start()
    rig.to(MONDAY + 1 + 171, 30_000)
    rig.goal(r={X: 0.5}, d={Y: 0.3})
    rig.tick(3)
    assert len(rig.fake.bodies(CREATE)) == 1
    assert any("cannot be read any more" in a for a in rig.alerts())


# --- what the user decides ------------------------------------------------------------------


def test_a_new_hour_after_a_start_trades_again(rig):
    """The counterpart of the tests below: without a lock the same hour does trade."""
    rig.start()
    rig.to(MONDAY + 2, 30_000)
    rig.goal(d={X: 0.5})
    rig.tick(3)
    assert len(rig.fake.bodies(CREATE)) == 1


def test_a_start_never_unlocks_new_risk(rig):
    rig.desk.state.activation = ""
    rig.runner._save()
    rig.start()
    rig.to(MONDAY + 2, 30_000)
    rig.goal(d={X: 0.5})
    rig.tick(3)
    assert not rig.fake.bodies(CREATE)


@pytest.mark.parametrize(
    "change",
    [dict(decision="OTHER"), dict(limits=dict(exposure="2.9")), dict(rounding="0.00001")],
)
def test_another_value_locks_new_risk(tmp_path, rig, change):
    rig.config = run.read_config(written(tmp_path, **change))
    rig.start()
    rig.to(MONDAY + 2, 30_000)
    rig.goal(d={X: 0.5})
    rig.tick(3)
    assert not rig.fake.bodies(CREATE) and "locked" in rig.desk.halts("R")


def test_other_code_locks_new_risk_and_a_new_chat_does_not(tmp_path, rig, monkeypatch):
    mark = rig.config.fingerprint()
    assert run.read_config(written(tmp_path, telegram_chat=5)).fingerprint() == mark
    monkeypatch.setattr(run, "code", lambda: "other")
    assert rig.config.fingerprint() != mark


def test_activation_needs_the_shown_number(rig):
    for wrong in ("", rig.config.fingerprint()[:11], "0" * 12):
        with pytest.raises(SystemExit):
            run.activate(rig.config, rig.store, wrong)


def test_a_pause_holds_until_it_is_taken_back(rig):
    rig.store.wish("pause", 0)
    rig.goal(r={X: 0.5})
    rig.tick(2)
    rig.start()
    rig.to(MONDAY + 2, 30_000)
    rig.goal(d={X: 0.5})
    rig.tick(2)
    assert not rig.fake.bodies(CREATE)
    rig.store.wish("unpause", 0)
    rig.tick(2)
    assert len(rig.fake.bodies(CREATE)) == 1


@pytest.mark.parametrize("name", sorted(LIMITS))
def test_no_limit_has_a_default(tmp_path, name):
    path = written(tmp_path)
    body = json.loads(path.read_text("utf-8"))
    del body["limits"][name]
    path.write_text(json.dumps(body), "utf-8")
    with pytest.raises(SystemExit, match=name):
        run.read_config(path)


@pytest.mark.parametrize(
    "change",
    [
        dict(limits=dict(exposure=1.5)),
        dict(limits=dict(exposure="NaN")),
        dict(limits=dict(exposure=None)),
        dict(limits=dict(quote_age="5000")),
        dict(limits=dict(quote_age=5000.5)),
        dict(limits=dict(outage="3")),
        dict(limits=dict(shares={"R": "0.7", "D": "0.7"})),
        dict(limits=dict(rest={"count": 2})),
        dict(limits=dict(more="1")),
        dict(capital=250),
        dict(account="sub"),
        dict(account=None),
        dict(more=1),
    ],
)
def test_a_configuration_with_a_doubt_is_refused(tmp_path, change):
    with pytest.raises(SystemExit):
        run.read_config(written(tmp_path, **change))


def test_a_complete_configuration_is_read(tmp_path):
    rest = {"count": 3, "gap": 5, "length": 7}
    limits = dict(outage=6, shares={"R": "0.4", "D": "0.6"}, rest=rest)
    config = run.read_config(written(tmp_path, limits=limits, telegram_chat=7))
    assert config.limits.rest == live.Rest(3, 5, 7) and config.limits.shares["D"] == D("0.6")
    assert config.limits.outage == 6 and config.data == tmp_path / "demo"


@pytest.mark.parametrize(
    "change",
    [
        lambda f: setattr(f, "uid", 999),
        lambda f: setattr(f, "wallet_rights", ["Withdraw"]),
        lambda f: (setattr(f, "wallet", D(900)), f.trade(X, D(1), "app")),
        lambda f: f.stops.update({Y: STRAY}),
        lambda f: setattr(f, "mode", "REGULAR_MARGIN"),
        lambda f: setattr(f, "wallet", D("249.99")),
    ],
)
def test_only_an_empty_account_of_the_right_kind_is_taken_over(tmp_path, rig, change):
    store = run.Store(tmp_path / "new.sqlite", rig.config.account)
    change(rig.fake)
    with pytest.raises((SystemExit, rules.Hold, bybit.Unclear)):
        wait(run.begin(rig.config, store, rig.reach()))
    assert store.load() is None and not rig.fake.paths()


def test_an_account_is_taken_over_once_and_starts_on_a_monday(rig):
    assert rig.desk.state.first == MONDAY and rig.desk.state.campaign == "abc"
    with pytest.raises(SystemExit):
        wait(run.begin(rig.config, rig.store, rig.exchange))
    store = run.Store(rig.path.with_name("late.sqlite"), rig.config.account)
    rig.to(MONDAY + 168)  # exactly at the decision: too late for this Monday
    assert wait(run.begin(rig.config, store, rig.reach())).first == MONDAY + 336


def test_the_commands_for_a_running_program_open_no_connection(tmp_path, capsys):
    path = written(tmp_path)
    run.main(["pause", "--config", str(path)])
    with pytest.raises(SystemExit):
        run.main(["absent", "dR-1-0-X", "--config", str(path)])
    run.main(["absent", "dR-1-0-X", "--confirm", "dR-1-0-X", "--config", str(path)])
    store = run.Store(tmp_path / "demo/d121-live-demo.sqlite", str(UID))
    assert [w for _, w in store.wishes(0)] == ["pause", "absent dR-1-0-X"]


# --- alerts, the stream and the loop --------------------------------------------------------


class Enough(Exception):
    pass


def test_alerts_arrive_in_order_and_a_failure_is_tried_again(tmp_path):
    store = run.Store(tmp_path / "a.sqlite", "1")
    for words in ("first", "second"):
        store.alert(1, live.Alert(words, words == "first"))
    heard, slept = [], []

    class Bot:
        async def call(self, method, payload):
            if len(slept) < 2:
                raise BotError(429, 30)
            heard.append((method, payload["chat_id"], payload["text"]))

    async def sleep(seconds):
        slept.append(seconds)
        if store.untold() is None:
            raise Enough

    with pytest.raises(Enough):
        asyncio.run(run.pass_on(store, Bot(), 7, lambda: 5, sleep))
    assert slept == [30, 30, 2]
    assert heard == [
        ("sendMessage", 7, "[D121 데모] 긴급: first"),
        ("sendMessage", 7, "[D121 데모] second"),
    ]


def test_a_failed_look_does_not_end_the_program(rig, monkeypatch):
    seen = []

    async def tick():
        seen.append(1)
        rig.runner.watcher.wake.set()
        if len(seen) == 3:
            raise asyncio.CancelledError
        raise RuntimeError("secret detail")

    monkeypatch.setattr(rig.runner, "tick", tick)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run.watch(rig.runner))
    (text,) = set(rig.alerts())
    assert len(rig.alerts()) == 2 and text.startswith("a look failed: RuntimeError at ")


def test_the_stream_only_wakes_the_desk(rig):
    """The registered stream code drives the watcher; its messages never reach the books."""
    from contextlib import asynccontextmanager

    from richletsgo.exchange.bybit.streams import StreamRunner

    watcher = rig.runner.watcher
    watcher.up = False
    said = [
        {"op": "auth", "success": True},
        {"op": "subscribe", "success": True},
        {"topic": "execution", "data": [{"execQty": "nonsense"}]},
    ]
    states = []

    class Socket:
        async def send(self, data):
            pass

        async def receive(self):
            if len(said) == 1:
                watcher.wake.clear()  # what the connection itself has set
            if not said:
                states.append((watcher.up, watcher.wake.is_set()))
                raise ConnectionError
            await asyncio.sleep(0)
            return said.pop(0)

    class Sockets:
        @asynccontextmanager
        async def connect(self, url):
            assert url == "wss://stream-demo.bybit.com/v5/private"
            yield Socket()

    async def sleep(seconds):
        if states:
            raise Enough
        await asyncio.sleep(3600)

    async def go():
        stream = StreamRunner(bybit.settings(), rig.clock, Sockets(), sleep, lambda _: None)
        await stream.private(watcher, watcher.synchronize)

    with pytest.raises(Enough):
        asyncio.run(go())
    assert states == [(True, True)] and not watcher.up and rig.held() == (0, 0)


# --- the Codex review of 086ed21 ------------------------------------------------------------


def told(rig, answer):
    """The next answers about the key are exactly this."""
    rig.fake.user_query_api = lambda _: answer


GOOD = {"ContractTrade": ["Order", "Position"], "Wallet": []}
FOREIGN = [
    {"userID": 999, "permissions": {"Wallet": ["Withdraw"]}},
    {"userID": 999},
    {"userID": "999", "readOnly": 0, "permissions": GOOD},
    {"permissions": {"Wallet": ["AccountTransfer"]}},
    {"userID": UID, "readOnly": 1},
    {"userID": UID, "readOnly": 0, "permissions": {**GOOD, "ContractTrade": ["Order"]}},
]
VAGUE = [
    {},
    {"userID": UID, "readOnly": 0},
    {"userID": UID, "readOnly": 0, "permissions": []},
    {"userID": UID, "readOnly": 0, "permissions": {"ContractTrade": ["Order", "Position"]}},
    {"userID": UID, "readOnly": 0, "permissions": {**GOOD, "Wallet": None}},
    {"userID": UID, "readOnly": 0, "permissions": {"Wallet": []}},
    {"userID": UID, "readOnly": 0, "permissions": {**GOOD, "ContractTrade": "Order Position"}},
    {"userID": str(UID), "readOnly": 0, "permissions": GOOD},
    {"userID": UID, "permissions": GOOD},
    10003,
    33004,
    None,
    [],
]


@pytest.mark.parametrize(
    "answer, found",
    [(a, bybit.FOREIGN) for a in FOREIGN] + [(a, bybit.VAGUE) for a in VAGUE],
)
def test_p1_1_a_wrong_or_partial_answer_about_the_key_takes_the_proof_back(rig, answer, found):
    entered(rig)
    good = rig.fake.user_query_api
    rig.fake.stops.clear()
    count = len(rig.fake.paths())
    told(rig, answer)
    rig.tick(40)
    assert not rig.exchange.proven and wait(rig.exchange.identify()) == found
    assert len(rig.fake.paths()) == count  # neither an order nor a stop
    words = "another account" if found == bybit.FOREIGN else "is not complete"
    assert any(words in a for a in rig.alerts())
    rig.fake.user_query_api = good
    rig.tick(2)
    assert rig.exchange.proven and len(rig.fake.paths()) > count  # the proof can come back


@pytest.mark.parametrize("answer", [*FOREIGN, *VAGUE])
def test_p1_1_no_new_risk_with_such_an_answer(rig, answer):
    rig.tick()
    told(rig, answer)
    rig.goal(r={X: 0.5})
    rig.tick(3)
    assert not rig.fake.paths()


@pytest.mark.parametrize("fault", ["lost", 10000, 10006, 10016])
def test_p1_1_silence_keeps_the_proof_for_protection_only(rig, fault):
    entered(rig)
    rig.fake.faults["/v5/user/query-api"] = fault
    rig.next(d={Y: 0.3})
    rig.tick(3)
    assert len(rig.fake.bodies(CREATE)) == 1 and rig.exchange.proven
    rig.fake.stops.clear()
    rig.tick(3)
    assert rig.fake.bodies(STOP)


def slow_file(rig, ms, name="note"):
    """Writing takes this long."""
    real = getattr(rig.store, name)

    def write(*a):
        out = real(*a)
        rig.later(ms)
        return out

    setattr(rig.store, name, write)


@pytest.mark.parametrize("before, sent", [(3, 1), (2, 0), (1, 0)])
def test_p1_2_the_window_is_asked_again_after_the_file_is_written(rig, before, sent):
    rig.tick()
    end = live.hour_ms(MONDAY + 1) + live.WINDOW
    rig.clock.set(datetime.fromtimestamp(0, UTC) + timedelta(milliseconds=end - before))
    slow_file(rig, 2)
    rig.goal(r={X: 0.5})
    rig.tick()
    assert len(rig.fake.bodies(CREATE)) == sent
    if not sent:
        rig.quiet()  # it did not leave, so nothing of it was filled
        assert set(rig.answers().values()) == {"not sent"} and not rig.runner.link.sent
        rig.start()
        assert not rig.desk.pending()


@pytest.mark.parametrize("asking, writing, sent", [(2000, 0, 1), (2001, 0, 0), (0, 2001, 0)])
def test_p1_2_the_age_is_that_of_the_price_itself(rig, asking, writing, sent):
    rig.tick()
    good = rig.exchange.quote

    async def old(symbol):
        found = await good(symbol)
        return dataclasses.replace(found, at=found.at - 3000)

    rig.exchange.quote = old
    before_sending(rig, lambda: rig.later(asking))
    slow_file(rig, writing)
    rig.goal(r={X: 0.5})
    rig.tick()
    assert len(rig.fake.bodies(CREATE)) == sent
    assert not sent or not rig.desk.state.orders == {}


@pytest.mark.parametrize("change", ["stream", "clock"])
def test_p1_2_the_stream_and_the_clock_are_asked_again_too(rig, change):
    rig.tick()
    real = rig.store.note

    def note(*a):
        real(*a)
        if change == "stream":
            rig.runner.watcher.up = False
        else:
            rig.exchange.in_time = False

    rig.store.note = note
    rig.goal(r={X: 0.5})
    rig.tick()
    assert not rig.fake.bodies(CREATE) and not rig.desk.pending()


def test_p1_2_protection_does_not_wait_for_any_of_it(rig):
    entered(rig)
    rig.fake.stops.clear()
    rig.fake.faults[STOP] = 10001
    rig.to(MONDAY + 1, live.WINDOW + 1000)
    rig.runner.watcher.up = False
    rig.fake.faults["/v5/market/tickers"] = "lost"
    slow_file(rig, 9000)
    rig.tick(33)
    assert not rig.fake.position


HISTORY = "/v5/order/history"


def test_p1_3_an_order_that_cannot_be_looked_up_is_still_protected(rig):
    rig.fake.attach = False
    rig.fake.faults |= {CREATE: ["dropped"], STOP: 10001, HISTORY: "lost"}
    rig.goal(r={X: 0.5}, d={Y: 0.3})
    rig.tick(3)
    assert rig.held()[0] == rig.fake.position[X] > 0 and X in rig.desk.state.watch
    assert rig.fake.bodies(STOP)
    rig.tick(33)
    assert not rig.fake.position and not rig.desk.books.position(X)
    orders = rig.fake.bodies(CREATE)
    assert len(orders) == 2 and orders[1]["reduceOnly"] is True  # nothing twice, nothing new
    assert rig.desk.state.orders[orders[0]["orderLinkId"]].lost
    del rig.fake.faults[HISTORY]
    rig.tick(4)
    assert not rig.desk.pending() and rig.held() == (0, 0)  # now it can be shared out


def test_p1_3_one_order_without_an_answer_does_not_hold_up_another(rig):
    rig.fake.faults[CREATE] = ["dropped"]
    rig.goal(r={X: 0.5})
    rig.tick()
    (lost,) = rig.desk.pending()
    other = live.Order("dA-1-0-YUSDT", Y, D(-1), "emergency")
    rig.desk.state.orders = {other.id: other, lost.id: lost}  # the silent one is asked first
    rig.desk.journal.own(other.id, rig.desk.journal.begin(Y, "emergency").id, "emergency")
    rig.runner.link.sent[other.id] = 0
    good = rig.exchange.ended

    async def ended(order):
        if order.id == other.id:
            raise bybit.Unclear("no answer about this one")
        return await good(order)

    rig.exchange.ended = ended
    rig.tick(2)
    assert lost.final == lost.quantity and other.final is None


def test_p1_3_a_fired_stop_that_cannot_be_looked_up_is_held_and_explained_later(rig):
    rig.fake.faults[HISTORY] = "lost"
    real = rig.fake.order_create

    def at_once(p):
        out = real(p)
        rig.fake.fire(X)
        return out

    rig.fake.order_create = at_once
    rig.goal(r={X: 0.5})
    rig.tick(3)
    assert rig.held()[0] > 0 and rig.desk.state.strange  # the entry is booked, the stop waits
    del rig.fake.faults[HISTORY]
    rig.tick(3)
    rig.quiet()
    assert rig.held() == (0, 0)


def broken(*_):
    raise sqlite3.OperationalError("database is locked")


def test_p1_4_protection_goes_on_when_the_commands_cannot_be_read(rig):
    entered(rig)
    rig.store.wishes = broken
    rig.next(d={Y: 0.3})
    rig.fake.stops.clear()
    rig.fake.faults[STOP] = 10001
    rig.tick()
    assert X in rig.desk.state.watch and rig.fake.bodies(STOP)
    rig.tick(33)
    assert not rig.fake.position
    assert not [o for o in rig.fake.bodies(CREATE)[1:] if not o.get("reduceOnly")]
    assert any("the commands cannot be read" in a for a in rig.alerts())


def test_p1_4_new_risk_waits_for_the_commands(rig):
    good = rig.store.wishes
    rig.store.wishes = broken
    rig.goal(r={X: 0.5})
    rig.tick(3)
    assert not rig.fake.bodies(CREATE)
    rig.store.wishes = good
    rig.tick(3)
    assert len(rig.fake.bodies(CREATE)) == 1


def failing(rig):
    """Every write of the desk's own state fails until this is called."""
    real = rig.store.save
    rig.store.save = broken
    return lambda: setattr(rig.store, "save", real)


def test_p1_4_a_command_counts_only_once_it_is_saved(rig):
    rig.store.wish("pause", 0)
    rig.tick(2)
    repair = failing(rig)
    rig.store.wish("unpause", 0)
    rig.goal(r={X: 0.5})
    rig.tick(3)
    assert rig.desk.state.paused and rig.runner.link.wish == 1 and not rig.fake.bodies(CREATE)
    assert rig.store.db.execute("select answer from wishes").fetchall() == [("done",), (None,)]
    repair()
    rig.tick(2)
    assert not rig.desk.state.paused and len(rig.fake.bodies(CREATE)) == 1
    assert rig.store.db.execute("select answer from wishes").fetchall() == [("done",)] * 2


def test_p1_4_a_pause_that_cannot_be_saved_holds_all_the_same(rig):
    repair = failing(rig)
    rig.store.wish("pause", 0)
    rig.tick()
    assert rig.desk.state.paused and rig.runner.link.wish == 0
    repair()
    rig.goal(r={X: 0.5})
    rig.tick(2)
    assert rig.desk.state.paused and rig.runner.link.wish == 1 and not rig.fake.bodies(CREATE)


def test_p1_4_an_order_is_not_called_absent_without_the_file(rig):
    rig.fake.faults[CREATE] = ["lost"]
    rig.goal(r={X: 0.5})
    rig.tick()
    (order,) = rig.desk.pending()
    repair = failing(rig)
    rig.store.wish(f"absent {order.id}", 0)
    rig.tick()
    assert order.lost and order.final is None and order.id in rig.runner.link.sent
    assert not rig.runner.link.absent
    repair()
    rig.tick()
    assert order.final == 0 and not order.lost and not rig.runner.link.sent


def hidden_order(rig):
    """Carried out, but neither the answer nor the order itself can be seen."""
    rig.fake.faults[CREATE] = ["dropped"]
    rig.goal(r={X: 0.5})
    rig.tick()
    (order,) = rig.desk.pending()
    rig.fake.hidden.add(order.id)
    return order


@pytest.mark.parametrize(
    "seen", ["long ago", "before", "in the same look", "while asking", "asking late"]
)
def test_p2_5_an_order_with_an_execution_cannot_be_called_absent(rig, seen):
    order = hidden_order(rig)
    if seen in ("before", "long ago"):
        rig.tick()
        rig.later(8 * live.DAY if seen == "long ago" else 0)
        rig.tick(2)
    elif seen in ("while asking", "asking late"):
        rig.fake.hidden.add("e1")
        rig.tick()
        rig.later(1_200_000 if seen == "asking late" else 0)
        good = rig.exchange.ended
        asked = []

        async def ended(o):
            asked.append(o)
            if len(asked) == 2:  # the second time it is asked because of the command
                rig.fake.hidden.discard("e1")
            return await good(o)

        rig.exchange.ended = ended
    rig.store.wish(f"absent {order.id}", 0)
    rig.tick()
    (answer,) = rig.store.db.execute("select answer from wishes").fetchone()
    assert answer == "the exchange shows an execution of this order"
    assert order.final is None and order.lost
    rig.fake.hidden.clear()
    rig.tick(3)
    rig.quiet()
    assert rig.held()[0] == rig.fake.position[X] == order.final


def test_p2_5_absent_needs_an_account_that_answers_and_explains_itself(rig):
    order = hidden_order(rig)
    rig.fake.hidden.add("e1")
    rig.fake.faults["/v5/account/info"] = "lost"
    rig.store.wish(f"absent {order.id}", 0)
    rig.tick()
    del rig.fake.faults["/v5/account/info"]
    rig.desk.state.strange["e9"] = "belongs to no order of ours"
    rig.store.wish(f"absent {order.id}", 0)
    rig.tick()
    assert [a for (a,) in rig.store.db.execute("select answer from wishes order by id")] == [
        "the exchange did not answer; ask again",
        "an execution is still unexplained",
    ]
    assert order.lost and order.final is None


def test_p2_5_a_desk_that_stops_does_not_end_an_unexplained_order(rig, monkeypatch):
    order = hidden_order(rig)
    rig.fake.hidden.add("e1")
    rig.runner.link.sent.clear()

    def stop():
        raise rules.Hold("something contradicts itself")

    monkeypatch.setattr(rig.desk, "_trade", stop)
    rig.tick(2)
    assert order.lost and order.final is None


@pytest.mark.parametrize("restart", [False, True])
def test_p2_5_an_execution_after_all_opens_the_order_again(rig, restart):
    order = hidden_order(rig)
    rig.fake.hidden.add("e1")
    rig.store.wish(f"absent {order.id}", 0)
    rig.tick()
    assert order.final == 0
    rig.fake.hidden.discard("e1")
    rig.tick()
    assert rig.held()[0] == rig.fake.position[X]
    assert order.final is None and order.lost and "an order has no answer" in rig.desk.halts("D")
    assert any("it is looked up again" in a for a in rig.alerts())
    if restart:
        rig.start()
        assert rig.desk.pending()[0].lost
    rig.fake.hidden.clear()
    rig.tick(3)
    rig.quiet()
    assert len(rig.fake.bodies(CREATE)) == 1


def fires_at_once(rig, **odd):
    """The stop of the next entry triggers before any look; `odd` is what differs about it."""
    real = rig.fake.order_create

    def at_once(p):
        out = real(p)
        if not p.get("reduceOnly"):
            stop = rig.fake.stops[p["symbol"]]["orderId"]
            rig.fake.fire(p["symbol"])
            rig.fake.orders[stop] |= {k: v for k, v in odd.items() if k in rig.fake.orders[stop]}
            rig.fake.fills[-1] |= {k: v for k, v in odd.items() if k == "orderLinkId"}
        return out

    rig.fake.order_create = at_once


def test_p2_6_a_stop_with_a_name_of_its_own_is_still_ours(rig):
    fires_at_once(rig, orderLinkId="made-by-the-exchange")
    rig.goal(r={X: 0.5})
    rig.tick(3)
    rig.quiet()
    assert rig.held() == (0, 0) and len(rig.desk.journal.stops()) == 1


def test_p2_6_a_seen_stop_with_a_name_of_its_own_is_ours_too(rig):
    entered(rig)
    rig.fake.stops[X]["orderLinkId"] = "made-by-the-exchange"
    rig.tick()
    rig.fake.fire(X)
    rig.fake.fills[-1]["orderLinkId"] = "made-by-the-exchange"
    rig.tick(2)
    rig.quiet()
    assert rig.held() == (0, 0)


@pytest.mark.parametrize(
    "odd",
    [
        dict(side="Buy", triggerDirection=1),
        dict(side="Buy"),
        dict(triggerDirection=1),
        dict(triggerDirection=0),
        dict(qty=""),
        dict(qty="0.1"),
        dict(qty="9"),
        dict(triggerPrice="80.01"),
        dict(triggerPrice=""),
        dict(triggerBy="MarkPrice"),
        dict(stopOrderType="TakeProfit"),
    ],
)
def test_p2_6_a_stop_that_contradicts_the_position_is_not_shared_out(rig, odd):
    fires_at_once(rig, **odd)
    rig.goal(r={X: 0.5}, d={Y: 0.3})
    rig.tick(3)
    assert rig.desk.state.strange and rig.held()[0] > 0 and not rig.desk.journal.stops()
    assert len(rig.fake.bodies(CREATE)) == 1  # and nothing new is started


def test_p2_6_a_price_of_an_earlier_holding_proves_nothing(rig):
    entered(rig, d={X: 0.5})  # its stop was asked for at 80
    rig.next(d={X: 0.0})
    rig.tick(4)
    assert not rig.fake.position
    rig.fake.price[X] = D(90)
    fires_at_once(rig, triggerPrice="80")
    rig.next(d={X: 0.5})
    rig.tick(3)
    assert rig.fake.bodies(CREATE)[-1]["stopLoss"] != "80" and rig.desk.state.strange


def test_p2_6_a_moved_stop_of_an_earlier_holding_proves_nothing(rig):
    entered(rig, d={X: 0.5})
    wait(rig.runner._set_stop(live.SetStop(X, D(85))))
    rig.next(d={X: 0.0})
    rig.tick(4)
    rig.fake.price[X] = D(90)
    fires_at_once(rig, triggerPrice="85")
    rig.next(d={X: 0.5})
    rig.tick(3)
    assert rig.desk.state.strange and not rig.desk.journal.stops()


def test_p2_6_a_stop_cannot_make_the_position_larger(rig):
    entered(rig)
    size = text(rig.fake.position[X])
    rig.fake.orders["s-x"] = rig.fake.stops[X] | dict(orderId="s-x", orderStatus="Filled", qty=size)
    rig.fake.trade(X, D("0.1"), "s-x", stop="StopLoss")
    rig.tick(2)
    assert "s-x" not in rig.desk.state.stop_ids and rig.desk.state.strange


def test_p2_6_only_what_came_before_a_fill_explains_it(rig):
    entered(rig)
    (fill,) = rig.desk.journal.fills.values()
    assert rig.runner._asked(X, fill.seq) == (0, set())
    later = dataclasses.replace(fill, seq=fill.seq + 1)
    assert rig.runner._asked(X, later.seq) == (fill.quantity, {D(80)})


@pytest.mark.parametrize("answer, ours", [(None, True), ("dropped", True), (10001, False)])
def test_p2_6_only_a_stop_that_could_stand_there_is_a_reason(rig, answer, ours):
    """A stop moved to 85 fires before it was seen; a refused request to do so is no reason."""
    entered(rig)
    rig.fake.faults[STOP] = [answer]
    wait(rig.runner._set_stop(live.SetStop(X, D(85))))
    rig.fake.protect(X, "85")
    rig.fake.stops[X]["orderId"] = "s-new"
    rig.fake.fire(X)
    rig.tick(3)
    assert (rig.held() == (0, 0)) == ours and bool(rig.desk.state.strange) != ours


FUNDING = "/v5/market/funding/history"


def level(rig, **limits):
    """R and D hold the same against each other, and the next hour has begun."""
    entered(rig, r={X: 0.4}, d={X: -0.4})
    assert not rig.fake.position
    rig.next(r={X: 0.4}, d={X: -0.4, Y: 0.3})


def coming(rig, hours, every=8, symbol=X):
    """The exchange's own calendar: the next settlement of the contract."""
    at = str(live.hour_ms(MONDAY + 2 + hours))
    rig.fake.next[symbol] = dict(nextFundingTime=at, fundingIntervalHour=str(every))


def test_p2_7_no_new_risk_while_the_books_owe_each_other(rig):
    level(rig)
    rig.fake.faults[FUNDING] = "lost"
    rig.fake.rates[X, live.hour_ms(MONDAY + 2)] = D("0.001")
    rig.tick(4)
    assert rig.runner.link.known > live.hour_ms(MONDAY + 2)
    assert "a settlement is not known" in rig.desk.halts("D")
    assert len(rig.fake.bodies(CREATE)) == 2
    rig.start()
    rig.tick()
    assert "a settlement is not known" in rig.desk.halts("D")  # also after a restart
    del rig.fake.faults[FUNDING]
    rig.tick(3)
    assert rig.desk.books.side["R"].funding < 0
    assert "a settlement is not known" not in rig.desk.halts("D")
    coming(rig, 8)
    rig.tick()
    rig.next(r={X: 0.4}, d={X: -0.4, Y: 0.3})
    rig.tick(4)
    assert len(rig.fake.bodies(CREATE)) == 3


def test_p2_7_the_first_seconds_of_an_hour_count_as_unknown_too(rig):
    level(rig)
    rig.to(MONDAY + 2, 3000)
    rig.tick(3)
    assert rig.runner.link.rated < MONDAY + 2 and not rig.runner.link.owed
    assert "a settlement is not known" in rig.desk.halts("D")
    assert len(rig.fake.bodies(CREATE)) == 2


def test_p2_7_a_failed_question_never_means_that_there_was_none(rig):
    level(rig)
    rig.fake.faults[FUNDING] = "lost"
    rig.to(MONDAY + 2, 700_000)
    rig.tick(3)
    assert rig.runner.link.owed and any("still not known" in a for a in rig.alerts())
    rig.fake.rates[X, live.hour_ms(MONDAY + 2)] = D("0.001")
    del rig.fake.faults[FUNDING]
    rig.tick()
    assert rig.desk.books.side["R"].funding < 0 and not rig.runner.link.owed


PLAN = "/v5/market/tickers"
NONE = dict(nextFundingTime="", fundingIntervalHour="")


def across(rig, before, after, late=30_000):
    """R and D cancel out; the plan as it is seen before this hour, and after it."""
    entered(rig, r={X: 0.4}, d={X: -0.4})
    for plan in (before, after):
        if plan is None:
            rig.fake.next[X] = NONE
        else:
            coming(rig, *plan)
        rig.tick(2)
        if plan is before:
            rig.next(r={X: 0.4}, d={X: -0.4, Y: 0.3})
            rig.to(MONDAY + 2, late)
    return bool(rig.runner.link.owed)


@pytest.mark.parametrize(
    "before, after, soon, later",
    [
        ((6, 8), (6, 8), False, False),  # the same plan on both sides has none in between
        ((0, 8), (8, 8), True, True),  # it was announced, and it has happened
        ((0, 8), (0, 8), True, True),  # announced; the plan has not moved on yet
        ((0, 8), (6, 8), True, True),  # announced, whatever is said afterwards
        ((0, 8), None, True, True),
        ((6, 8), (8, 8), True, True),  # only said afterwards, but clearly
        (None, (8, 8), True, True),
        ((6, 8), (7, 8), True, False),  # changed meanwhile: neither side proves anything
        ((6, 8), (6, 4), True, False),
        ((6, 4), (6, 4), True, False),  # a plan that contradicts itself
        ((-1, 8), (-1, 8), True, False),  # an old one that is still shown
        ((8, 8), (6, 8), True, False),  # the first plan leaves this hour out
        (None, (6, 8), True, False),  # what is said now does not count for the past
        (None, None, True, False),  # no plan at all: the ten minutes decide
    ],
)
def test_r2_a_the_plan_has_to_cover_the_hour(tmp_path, before, after, soon, later):
    for name, late, owed in (("soon", 30_000, soon), ("later", 700_000, later)):
        (tmp_path / name).mkdir()
        rig = Rig(tmp_path / name)
        assert across(rig, before, after, late) == owed
        assert ("a settlement is not known" in rig.desk.halts("D")) == owed


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("change", ["plan", "silence", "no plan", "time", "next settlement"])
def test_r2_a_a_settlement_that_was_due_waits_for_its_value(rig, change, restart):
    level(rig)
    coming(rig, 8)
    rig.tick()
    name = f"{X}@{live.hour_ms(MONDAY + 2)}"
    assert rig.runner.link.owed == {name: True}
    if change == "plan":
        coming(rig, 6)
    elif change == "silence":
        rig.fake.faults[PLAN] = "lost"
    elif change == "no plan":
        rig.fake.next[X] = NONE
    elif change == "next settlement":
        coming(rig, 16)
    if restart:
        rig.start()
    rig.tick(3)
    rig.to(MONDAY + 2, 610_000)
    rig.tick(3)
    rig.fake.faults.pop(PLAN, None)
    for _ in range(9 if change == "next settlement" else 1):
        rig.next(r={X: 0.4}, d={X: -0.4, Y: 0.3})
        rig.tick(2)
    assert rig.runner.link.owed[name] and len(rig.fake.bodies(CREATE)) == 2
    assert any(f"the settlement {name} is still not known" in a for a in rig.alerts())
    rig.fake.rates[X, live.hour_ms(MONDAY + 2)] = D("0.001")
    rig.tick()
    side = rig.desk.books.side
    assert side["R"].funding == -side["D"].funding == -D("0.001") * 100 * rig.held()[0]
    assert name not in rig.runner.link.owed


@pytest.mark.parametrize("blank", ["nextFundingTime", "fundingIntervalHour"])
@pytest.mark.parametrize("value", ["", "0", None])
def test_r2_a_half_a_plan_is_an_answer_without_one(rig, blank, value):
    coming(rig, 6)
    rig.fake.next[X][blank] = value
    assert wait(rig.exchange.schedule(X)) is None


def test_r2_a_the_plan_of_another_contract_is_no_answer(rig):
    good = rig.fake.market_tickers

    def other(p):
        reply = good(p)
        reply["list"][0]["symbol"] = Y
        return reply

    rig.fake.market_tickers = other
    with pytest.raises(bybit.Unclear):
        wait(rig.exchange.schedule(X))


def test_r2_c_the_exchange_s_clock_may_be_a_little_behind(rig):
    order = hidden_order(rig)
    late_fill(rig, rig.fake.now() - 3000)
    rig.fake.hidden.add("e1")
    rig.later(360_000)
    rig.tick()
    rig.runner.link.apart = 0  # only the order itself says from when on it is read
    rig.fake.hidden.clear()
    rig.tick(2)
    assert rig.held()[0] == D("0.6") and order.final == D("0.6")


def test_r2_c_an_order_older_than_a_week_can_still_be_called_absent(rig):
    order = hidden_order(rig)
    rig.fake.position.clear()
    rig.fake.average.clear()
    rig.fake.hidden.add("e1")
    rig.later(9 * live.DAY)
    rig.store.wish(f"absent {order.id}", 0)
    rig.tick()
    assert order.final == 0 and not order.lost


@pytest.mark.parametrize("fault, owed", [("lost", True), (10006, True), (None, False)])
def test_r2_a_silence_about_the_plan_is_not_an_answer_without_one(rig, fault, owed):
    level(rig)
    rig.fake.faults[PLAN] = fault
    rig.to(MONDAY + 2, 610_000)
    rig.tick(2)
    assert bool(rig.runner.link.owed) == owed


@pytest.mark.parametrize(
    "plan",
    [dict(nextFundingTime="soon"), dict(fundingIntervalHour="-8"), dict(nextFundingTime="-1")],
)
def test_r2_a_a_damaged_plan_is_no_answer_and_spares_the_price(rig, plan):
    level(rig)
    coming(rig, 6)
    rig.fake.next[X] |= plan
    rig.to(MONDAY + 2, 610_000)
    rig.tick(2)
    assert rig.runner.link.owed and wait(rig.exchange.quote(X)) is not None


def late_fill(rig, at, symbol=X):
    """The newest execution happened at `at` and is not listed yet. Returns what lists it."""
    rig.fake.fills[-1]["execTime"] = str(at)
    name = rig.fake.fills[-1]["execId"]
    rig.fake.hidden.add(name)
    return lambda: rig.fake.hidden.discard(name)


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("before, paid", [(1, True), (0, False)])
def test_r2_b_a_late_fill_before_the_hour_makes_them_owe_each_other(rig, restart, before, paid):
    at = live.hour_ms(MONDAY + 2)
    real, shows = rig.fake.order_create, []

    def create(p):
        out = real(p)
        if p["side"] == "Sell":
            shows.append(late_fill(rig, at - before))
        return out

    rig.fake.order_create = create
    rig.goal(r={X: 0.4}, d={X: -0.4})
    rig.tick(3)
    rig.fake.rates[X, at] = D("0.001")
    rig.next(r={X: 0.4}, d={X: -0.4, Y: 0.3})
    rig.tick(2)
    assert rig.runner.link.rated == MONDAY + 2 and not rig.desk.journal.fundings
    count = len(rig.fake.bodies(CREATE))
    if restart:
        rig.start()
    shows[0]()
    rig.tick()
    side = rig.desk.books.side
    size = rig.held()[0]
    assert size == -rig.held()[1] and len(rig.fake.bodies(CREATE)) >= count
    assert side["R"].funding == -side["D"].funding == (-size / 10 if paid else 0)
    rig.tick(3)
    rig.quiet()
    assert len(rig.desk.journal.fundings) == paid  # once


def test_r2_b_nothing_new_goes_out_before_that_is_known(rig):
    at = live.hour_ms(MONDAY + 2)
    entered(rig, r={X: 0.4}, d={X: -0.4})
    rig.next(r={X: 0.4}, d={X: -0.4, Y: 0.3})
    rig.runner.link.rated = MONDAY + 2  # as if the last fill had not been known in time
    rig.runner.link.again[X] = MONDAY + 2
    rig.fake.faults[FUNDING] = "lost"
    rig.tick(3)
    assert len(rig.fake.bodies(CREATE)) == 2 and list(rig.runner.link.owed) == [f"{X}@{at}"]


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("known", [True, False])
def test_r2_b_a_late_fill_can_also_show_a_real_position(rig, restart, known):
    """They seemed to cancel out, but the account itself had a position and was paid for it."""
    at = live.hour_ms(MONDAY + 2)
    entered(rig, r={X: 0.4}, d={X: -0.4})
    order = live.Order(f"dD-{MONDAY + 1}-7-{X}", X, D("0.1"), "safe")
    rig.desk.state.orders[order.id] = order
    rig.desk.journal.own(order.id, "D")
    rig.runner.link.sent[order.id] = rig.fake.now()
    order.final = order.quantity
    rig.fake.trade(X, D("0.1"), "o-late", order.id)
    show = late_fill(rig, at - 1)
    if known:
        rig.fake.rates[X, at] = D("0.001")
    rig.to(MONDAY + 2, 20)
    rig.fake.pay(X, D("0.001"))
    rig.to(MONDAY + 2, 30_000)
    rig.tick(2)
    name = f"{X}@{at}"
    assert (name in rig.desk.journal.fundings) == known == (name not in rig.runner.link.owed)
    if restart:
        rig.start()
    show()
    rig.tick()
    assert name not in rig.desk.journal.fundings and name not in rig.runner.link.owed
    assert not rig.desk.books.problems and not rig.desk.trouble
    side = rig.desk.books.side
    assert side["R"].funding + side["D"].funding == D("-0.01")
    rig.tick(2)  # what had no stop for that long is closed meanwhile
    assert rig.desk.books.wallet() == rig.fake.wallet


def by_hand(rig, name, symbol, quantity, at, listed=True):
    """An order of a strategy that was filled at `at`, whatever the desk would have done."""
    order = live.Order(name, symbol, D(quantity), "safe", final=D(quantity))
    rig.desk.state.orders[name] = order
    rig.desk.journal.own(name, name[1])
    rig.runner.link.sent[name] = at
    rig.fake.trade(symbol, D(quantity), f"o-{name}", name)
    show = late_fill(rig, at)
    if listed:
        show()
    return show


def test_r2_b_every_hour_since_the_first_late_fill_is_looked_at_again(rig):
    first, second, third = (live.hour_ms(MONDAY + n) for n in (2, 3, 4))
    entered(rig, r={X: 0.5})
    size = rig.held()[0]
    shows = [
        by_hand(rig, f"dD-{MONDAY + 1}-7-{X}", X, -size, first - 1, listed=False),
        by_hand(rig, f"dD-{MONDAY + 2}-7-{X}", X, D("0.1"), second + 1, listed=False),
    ]
    rig.fake.rates |= {(X, at): D("0.001") for at in (first, second, third)}
    rig.fake.attach = False
    for hour in (2, 3, 4):
        rig.to(MONDAY + hour, 30_000)
        rig.tick()
    assert rig.runner.link.rated == MONDAY + 4 and not rig.desk.journal.fundings
    for show in shows:
        show()
    rig.tick()
    paid = {f"{X}@{at}" for at in (first, second, third)}  # what was left over was closed
    assert set(rig.desk.journal.fundings) == paid and not rig.fake.position
    assert not rig.runner.link.again and not rig.runner.link.owed


def test_r2_b_late_fills_can_show_that_nobody_held_it(rig):
    at = live.hour_ms(MONDAY + 2)
    entered(rig, r={X: 0.4}, d={X: -0.4})
    size = rig.held()[0]
    shows = [
        by_hand(rig, f"dR-{MONDAY + 1}-7-{X}", X, -size, at - 2, listed=False),
        by_hand(rig, f"dD-{MONDAY + 1}-7-{X}", X, size, at - 1, listed=False),
    ]
    rig.fake.rates[X, at] = D("0.001")
    rig.to(MONDAY + 2, 30_000)
    rig.tick(2)
    assert rig.desk.journal.fundings
    rig.fake.faults[FUNDING] = "lost"
    for show in shows:
        show()
    rig.tick()
    assert rig.held() == (0, 0) and not rig.desk.journal.fundings and not rig.runner.link.owed


def test_r2_b_a_settlement_that_stands_is_not_asked_for_again(rig):
    at = live.hour_ms(MONDAY + 2)
    level(rig)
    rig.fake.rates[X, at] = D("0.001")
    rig.tick(2)
    paid = dict(rig.desk.journal.fundings)
    rig.fake.faults[FUNDING] = "lost"
    rig.runner.link.again[X] = MONDAY + 2
    assert not rig.runner._settled()
    rig.tick()
    assert rig.desk.journal.fundings == paid and len(paid) == 1
    assert not rig.runner.link.owed and rig.runner._settled()


def test_r2_a_what_was_due_outlives_the_plan_that_named_it(rig):
    level(rig)
    coming(rig, 8)
    rig.tick()
    name = f"{X}@{live.hour_ms(MONDAY + 2)}"
    for hours in range(9, 9 + 2 * run.PLANS):
        coming(rig, hours, 1)
        rig.tick()
    assert len(rig.runner.link.plans[X]) == run.PLANS
    assert all(live.hour_ms(MONDAY + 2) not in plan[2:] for plan in rig.runner.link.plans[X])
    rig.runner.link.again[X] = MONDAY + 2  # a late fill does not make it uncertain either
    rig.to(MONDAY + 2, 700_000)
    rig.tick(2)
    assert rig.runner.link.owed == {name: True}


def hourly(rig, hours, *, first, rate="0.0001"):
    """A settlement every hour, each announced; all but the first are published."""
    for n in range(hours):
        at = MONDAY + 2 + n
        coming(rig, n + 1, 1)
        if n:
            rig.fake.rates[X, live.hour_ms(at)] = D(rate)
        rig.to(at, 30_000)
        rig.tick()
    assert f"{X}@{first}" not in {*rig.runner.link.owed, *rig.desk.journal.fundings}


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("hours", [8, 30])
def test_r3_a_what_was_due_is_known_even_when_it_did_not_seem_to_matter(rig, restart, hours):
    """Only a late fill shows that they cancelled out; the plans have long changed by then."""
    at = live.hour_ms(MONDAY + 2)
    entered(rig, r={X: 0.4})
    size = rig.held()[0]
    show = by_hand(rig, f"dD-{MONDAY + 1}-7-{X}", X, -size, at - 1, listed=False)
    coming(rig, 0, 1)
    rig.tick()
    hourly(rig, hours, first=at)
    count = len(rig.desk.journal.fundings)
    if restart:
        rig.start()
    show()
    rig.tick(2)
    assert rig.runner.link.owed == {f"{X}@{at}": True} and not rig.runner._settled()
    assert "a settlement is not known" in rig.desk.halts("R")
    assert len(rig.desk.journal.fundings) == hours - 1 >= count
    if restart:
        rig.start()
    rig.fake.rates[X, at] = D("0.001")
    rig.tick(3)
    side, paid = rig.desk.books.side, size * 100 * (D("0.001") + (hours - 1) * D("0.0001"))
    assert len(rig.desk.journal.fundings) == hours and rig.runner._settled()  # each once
    assert side["R"].funding == -side["D"].funding == -paid


def test_r3_a_a_plan_that_was_seen_long_ago_counts_after_a_long_silence(rig):
    level(rig)
    coming(rig, 0)
    rig.to(MONDAY + 1, 700_000)
    rig.tick()
    rig.later(6 * live.DAY + 20 * live.HOUR)  # the program did not run
    coming(rig, 7 * 24)
    rig.start()
    rig.tick(2)
    assert rig.runner.link.owed[f"{X}@{live.hour_ms(MONDAY + 2)}"] is True


def test_r3_a_what_is_owed_does_not_end_with_the_week(rig):
    level(rig)
    coming(rig, 8)
    rig.tick()
    coming(rig, 500)
    name = f"{X}@{live.hour_ms(MONDAY + 2)}"
    for _ in range(3):
        rig.later(3 * live.DAY)
        rig.runner.link.known = rig.fake.now() - 60_000  # it was running all the time
        rig.tick(2)
    assert live.hour_ms(MONDAY + 2) not in rig.runner.link.due[X]
    assert rig.runner.link.owed[name] is True


def test_r3_a_what_no_late_fill_can_reach_any_more_is_forgotten(rig):
    entered(rig, r={X: 0.4})
    for day in range(9):
        coming(rig, 24 * day, 24)
        rig.to(MONDAY + 1 + 24 * day, 700_000)
        rig.tick(2)
    now, due = rig.fake.now(), rig.runner.link.due[X]
    assert due == [live.hour_ms(MONDAY + 2 + 24 * day) for day in range(1, 9)]
    assert min(due) >= now - 7 * live.DAY


def test_r3_b_only_our_own_settlement_can_be_taken_back(rig):
    at = live.hour_ms(MONDAY + 2)
    level(rig)
    rig.fake.rates[X, at] = D("0.001")
    rig.tick(2)
    desk, name = rig.desk, f"{X}@{at}"
    ours = desk.journal.fundings[name]
    before = desk.books.side["R"].funding
    real = dataclasses.replace(ours, id="f0", amount=D("-0.01"))
    lookalike = dataclasses.replace(ours, at=at + live.HOUR, id=f"{X}@{at + live.HOUR}")
    lookalike = dataclasses.replace(lookalike, amount=D("-0.01"))
    misnamed = dataclasses.replace(ours, id="other")
    for paid in (real, lookalike, misnamed):
        desk.journal.fundings[paid.id] = paid
        with pytest.raises(rules.Hold):
            desk.unsettle(paid.id)
        assert desk.journal.fundings.pop(paid.id) == paid
    assert before < 0 and desk.books.side["R"].funding == before
    for _ in range(2):  # the second time there is nothing to take back
        desk.unsettle(name)
        assert name not in desk.journal.fundings and desk.books.side["R"].funding == 0


def test_r2_c_what_is_listed_late_everywhere_is_still_found(rig):
    """Neither the position nor the execution of a stop is shown for a minute."""
    entered(rig)
    good, before = (
        rig.fake.position_list,
        rig.fake.position_list({"settleCoin": "USDT", "limit": 200}),
    )
    rig.fake.fire(X)
    rig.fake.hidden.add(rig.fake.fills[-1]["execId"])
    rig.fake.position_list = lambda p: before if "settleCoin" in p else good(p)
    rig.later(60_000)
    rig.tick(2)
    assert rig.held()[0] > 0 and not rig.runner.link.apart
    rig.fake.position_list = good
    rig.fake.hidden.clear()
    rig.tick(2)
    assert rig.held() == (0, 0) and len(rig.desk.journal.stops()) == 1


def test_r2_c_an_absent_order_is_forgotten_after_a_week(rig):
    rig.runner.link.absent["gone"] = rig.fake.now()
    rig.later(8 * live.DAY)
    rig.tick()
    assert not rig.runner.link.absent


def since(rig):
    """From when on executions were read the last time."""
    return int(rig.fake.bodies("/v5/execution/list")[-1]["startTime"])


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("position", ["shown", "hidden"])
@pytest.mark.parametrize("stop", ["accepted", "refused"])
@pytest.mark.parametrize("first", ["order", "execution", "both"])
def test_r2_c_a_fill_that_is_listed_late_is_found_and_protected(
    rig, restart, position, stop, first
):
    rig.fake.attach = False
    rig.fake.faults[CREATE] = ["dropped"]
    if stop == "refused":
        rig.fake.faults[STOP] = 10001
    rig.goal(r={X: 0.5})
    good = rig.fake.position_list
    order = f"dR-{MONDAY + 1}-0-{X}"
    rig.fake.hidden |= {order, "e1"}
    if position == "hidden":
        rig.fake.position_list = lambda p: {"list": []} if "settleCoin" in p else good(p)
    rig.tick()
    rig.later(360_000)
    rig.tick()
    if restart:
        rig.start()
    for name in {"order": [order, "e1"], "execution": ["e1", order]}.get(first, []):
        rig.fake.hidden.discard(name)
        rig.tick(2)
        rig.later(360_000)
        rig.tick()
    rig.fake.hidden.clear()
    rig.fake.position_list = good
    rig.tick(2)
    assert rig.held()[0] == D("0.6") or not rig.fake.position  # booked, or already sold again
    rig.tick(35)
    rig.quiet()
    orders = rig.fake.bodies(CREATE)
    assert [o["orderLinkId"] for o in orders].count(order) == 1  # never sent again
    if stop == "accepted" and first == "both" and not restart:
        assert len(orders) == 1 and rig.fake.stops[X]["triggerPrice"]
    if stop == "accepted" and first == "both" and restart:  # bare for minutes: closed at once
        assert not rig.fake.position and orders[-1]["reduceOnly"] is True
    if stop == "refused":
        assert not rig.fake.position and orders[-1]["reduceOnly"] is True
    assert not rig.runner.link.sent and not rig.runner.link.apart
    assert since(rig) >= rig.runner.link.known - run.OVERLAP - 2000  # back to the usual


def test_r2_c_a_stop_that_is_listed_late_is_found_too(rig):
    entered(rig)
    rig.fake.fire(X)
    rig.fake.hidden.add(rig.fake.fills[-1]["execId"])
    rig.tick()
    rig.later(360_000)
    rig.tick(2)
    rig.start()
    rig.later(360_000)
    rig.tick()
    assert rig.held()[0] > 0 and rig.desk.trouble
    rig.fake.hidden.clear()
    rig.tick(2)
    rig.quiet()
    assert rig.held() == (0, 0) and len(rig.desk.journal.stops()) == 1


@pytest.mark.parametrize("restart", [False, True])
def test_r2_c_an_order_called_absent_is_still_watched_for(rig, restart):
    order = hidden_order(rig)
    rig.fake.hidden.add("e1")
    good = rig.fake.position_list
    rig.fake.position_list = lambda p: {"list": []}
    rig.store.wish(f"absent {order.id}", 0)
    rig.tick()
    assert order.final == 0 and list(rig.runner.link.absent) == [order.id]
    rig.later(720_000)
    rig.tick()
    if restart:
        rig.start()
    rig.fake.hidden.clear()
    rig.fake.position_list = good
    rig.tick(4)
    assert rig.held()[0] == D("0.6") and not rig.desk.pending()
    assert not rig.runner.link.absent and not rig.runner.link.sent


def test_r2_c_an_old_open_order_does_not_make_a_gap(rig):
    """Only what the ordinary look would miss is a gap; older than a week cannot be read."""
    rig.fake.faults[CREATE] = ["lost"]
    rig.goal(r={X: 0.5})
    rig.tick()
    for _ in range(9):
        rig.later(live.DAY)
        rig.fake.move(D(0))
        rig.runner.link.known = rig.fake.now() - 60_000  # it was running all the time
        rig.tick(2)
    assert rig.desk.pending()[0].lost and not any("have a gap" in a for a in rig.alerts())
    assert rig.runner.link.known > rig.fake.now() - 60_000


def test_p2_7_one_contract_does_not_wait_for_another(rig):
    entered(rig, r={X: 0.3, Y: 0.3}, d={X: -0.3, Y: -0.3})
    assert not rig.fake.position
    at = live.hour_ms(MONDAY + 2)
    rig.fake.rates[Y, at] = D("0.001")
    good = rig.exchange.rate

    async def rate(symbol, moment):
        if symbol == X:
            raise bybit.Unclear("no answer about this one")
        return await good(symbol, moment)

    rig.exchange.rate = rate
    rig.next(r={X: 0.3, Y: 0.3}, d={X: -0.3, Y: -0.3})
    rig.tick()
    assert list(rig.desk.journal.fundings) == [f"{Y}@{at}"]
    assert list(rig.runner.link.owed) == [f"{X}@{at}"]


def test_p2_7_the_strategies_own_loss_is_not_judged_meanwhile(rig):
    """K11: with the share of a settlement missing, neither side's loss is known."""
    level(rig)
    shares = {"R": D("0.0001"), "D": D("0.9999")}
    rig.desk.limits = dataclasses.replace(rig.desk.limits, shares=shares, daily=D("0.01"))
    rig.fake.faults[FUNDING] = "lost"
    rig.tick(2)
    assert "R" not in rig.desk.state.daily
    del rig.fake.faults[FUNDING]
    rig.fake.rates[X, live.hour_ms(MONDAY + 2)] = D("0.001")
    rig.tick(2)
    assert "R" in rig.desk.state.daily


def test_p2_7_protection_goes_on_meanwhile(rig):
    entered(rig, r={X: 0.4, Y: 0.3}, d={X: -0.4})
    rig.fake.faults |= {FUNDING: "lost", STOP: 10001}
    rig.next(r={X: 0.4, Y: 0.3}, d={X: -0.4})
    rig.fake.stops.clear()
    rig.tick(34)
    assert rig.runner.link.owed and not rig.fake.position


AT_THE_END = """
import sys, pytest
class End:
    def pytest_sessionfinish(self, session):
        print("closed:", session.items[0].module.LOOP.is_closed())
sys.exit(pytest.main(sys.argv[1:], plugins=[End()]))
"""


def test_p3_the_shared_loop_is_closed_at_the_end():
    """Left open, it made Windows end the run with an error although every test had passed."""
    name = "test_there_is_no_way_to_another_address"
    words = [AT_THE_END, "-q", "-p", "no:cacheprovider", "-k", name, __file__]
    done = subprocess.run(
        [sys.executable, "-c", *words], capture_output=True, text=True, timeout=60
    )
    assert done.returncode == 0 and "1 passed" in done.stdout and "closed: True" in done.stdout


def test_the_real_file_waits_for_the_disk(tmp_path, monkeypatch):
    monkeypatch.setattr(run.Store, "__init__", OPEN_FILE)
    store = run.Store(tmp_path / "desk.sqlite", str(UID))
    assert store.db.execute("pragma synchronous").fetchone() == (2,)  # FULL


# --- open orders of somebody else -----------------------------------------------------------


def test_a_foreign_open_order_pauses_until_the_user_ends_it(rig):
    entered(rig)
    count = len(rig.fake.bodies(CREATE))
    rig.fake.outside["z"] = dict(orderId="z", symbol=Y, qty="1", side="Buy", orderStatus="New")
    rig.next(d={X: 0.7})
    rig.tick(4)
    assert len(rig.fake.bodies(CREATE)) == count and rig.desk.state.paused
    assert any("open order is not ours" in t for t in rig.alerts())
    rig.store.wish("unpause", 0)
    rig.tick(2)
    assert rig.desk.state.paused and "z" in rig.fake.outside  # it is still there, untouched
    del rig.fake.outside["z"]
    rig.tick(2)
    assert rig.desk.state.paused  # that alone ends nothing
    rig.store.wish("unpause", 0)
    rig.next(d={X: 0.7})
    rig.tick(4)
    assert len(rig.fake.bodies(CREATE)) > count


@pytest.mark.parametrize("change", [{}, dict(triggerPrice="79"), dict(tpslMode="Partial")])
def test_our_stop_is_known_before_its_execution_is_listed(rig, change):
    """The stop of a new order can be shown while the execution behind it is not."""
    rig.goal(d={X: 0.5})
    rig.fake.hidden.update(f"e{n}" for n in range(9))
    rig.tick()
    assert rig.fake.position and not rig.desk.journal.fills
    rig.fake.stops[X] |= change
    rig.tick()
    assert bool(rig.runner.foreign) is bool(change) and rig.desk.state.paused is bool(change)


def test_open_orders_that_cannot_be_compared_hold_back_new_risk(rig):
    real = rig.fake.order_realtime
    rig.fake.order_realtime = lambda p: real(p) if "orderFilter" in p else {"list": [{}]}
    rig.goal(d={X: 0.5})
    rig.tick(3)
    assert not rig.fake.bodies(CREATE) and not rig.desk.state.paused
    rig.fake.order_realtime = real
    rig.tick(3)
    assert rig.fake.bodies(CREATE)


def test_a_known_stop_that_was_moved_is_no_foreign_order(rig):
    entered(rig)
    rig.tick()
    rig.fake.stops[X]["triggerPrice"] = "85"
    rig.tick()
    assert not rig.runner.foreign and not rig.desk.state.paused
