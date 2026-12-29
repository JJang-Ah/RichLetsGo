"""The D121 live desk's only way to the exchange, and only to the demo account (M2-22e, PR 2).

Turns Bybit's answers into the facts of d121_live and its decisions into requests. An answer that
is missing, damaged or about something else is `Unclear`, never an empty account. Nothing here
decides anything, and a request that changes something is sent once and never repeated.
Times are the exchange's, in UTC milliseconds.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

import d121_feed as feeds
import d121_live as live
import d121_live_books as ledger
import d121_live_orders as pieces
import d121_small as small

from richletsgo.config import BybitConfig
from richletsgo.exchange.bybit.rest import RestClient, Transport
from richletsgo.exchange.contracts import ErrorCode, ExchangeError
from richletsgo.marketdata.models import to_ms

ZERO = Decimal(0)
ENV = "d"  # the demo account; the real one is not in this code
KEY = "richletsgo/bybit-demo"  # the Trader's own demo key; d121_live_guard keeps them apart
WINDOW = 5_000  # the exchange refuses a request that is older than this
RECENT = 7 * live.DAY - live.HOUR  # demo orders are kept for seven days
CLOCK_LIMIT = 1_000
LOOKS = 3  # tries for one look at an account that does not change meanwhile
DONE = ("Filled", "Cancelled", "PartiallyFilledCanceled", "Rejected", "Deactivated")
OPEN = ("New", "PartiallyFilled", "Untriggered", "Triggered")
SENT, SAME, REFUSED, UNKNOWN = "sent", "unchanged", "refused", "unknown"
PROVEN, FOREIGN, VAGUE, SILENT = "proven", "foreign", "vague", "silent"
BUSY = (10000, 10002, 10006, 10016, 10429)  # refused before the key itself was looked at
BROKEN = (ArithmeticError, AttributeError, LookupError, TypeError, ValueError)


class Unclear(Exception):
    """No usable answer. Nothing is known, and nothing may be concluded from it."""


class Odd(ValueError):
    """An answer that says something it should not. The text is ours, so it may be shown."""


def why(problem: Exception) -> str:
    """Other errors may repeat a part of the answer in their text, so only their kind is shown."""
    return str(problem) if isinstance(problem, Odd) else type(problem).__name__


def settings() -> BybitConfig:
    """Demo addresses. One attempt per request: the next look asks again, never the transport."""
    return BybitConfig(
        rest_url="https://api-demo.bybit.com",
        private_ws_url="wss://stream-demo.bybit.com/v5/private",
        public_rest_url="https://api.bybit.com",
        public_ws_url="wss://stream.bybit.com/v5/public/linear",
        symbols=(),
        leverage=Decimal(1),  # not used here: K2 is compared by the desk
        recv_window_ms=WINDOW,
        timeout_seconds=10,
        retry_attempts=1,
        retry_delay_seconds=1,
        clock_limit_ms=CLOCK_LIMIT,
        clock_check_seconds=60,
        ws_ping_seconds=20,
        ws_backoff_seconds=1,
        ws_max_backoff_seconds=60,
        page_limit=50,
        trigger_by="LastPrice",
    )


# --- what the exchange said -----------------------------------------------------------------


def number(value: object) -> Decimal:
    if not isinstance(value, str) or not value:
        raise Odd("a number is missing")
    out = Decimal(value)
    if not out.is_finite():
        raise Odd("a number is not finite")
    return out


def maybe(value: object) -> Decimal | None:
    """A field that may be empty. Zero is what the exchange writes for no price."""
    return number(value) if value else None


def signed(size: Decimal, side: object) -> Decimal:
    if size < 0 or side not in ("Buy", "Sell"):
        raise Odd("a side is missing")
    return size if side == "Buy" else -size


@dataclass(frozen=True)
class Holdings:
    positions: Mapping[str, pieces.Position]
    unrealised: Decimal  # of the same answer as the marks
    wallet: Decimal
    available: Decimal | None
    one_way: bool

    def same(self, other: "Holdings") -> bool:
        """Nothing was traded, paid or moved between the two."""
        mine, yours = (
            {s: (p.quantity, p.average) for s, p in h.positions.items()} for h in (self, other)
        )
        return mine == yours and self.wallet == other.wallet


@dataclass(frozen=True)
class Look:
    """One consistent look: the account did not change while its parts were read."""

    at: int  # when it began
    holdings: Holdings
    stops: tuple[pieces.Stop, ...]
    fills: tuple[ledger.Fill, ...]  # in the exchange's order
    stopped: frozenset[str]  # orders among them that the exchange calls a stop loss
    settlements: tuple[ledger.Funding, ...]
    moved: Mapping[str, Decimal]  # deposits and withdrawals by their number
    isolated: bool
    first: int  # executions and the log were read from here on


@dataclass(frozen=True)
class Open:
    """An order of any kind that has not ended."""

    id: str  # the exchange's number
    name: str  # ours, if it is ours
    kind: str  # Market or Limit
    stop: pieces.Stop  # what it says as a stop order; mostly empty for an ordinary one


@dataclass(frozen=True)
class Placed:
    """How an order came about, as the exchange tells it."""

    at: int
    kind: str  # Market or Limit
    by: str  # createType; empty when it is not stated
    stop: str  # stopOrderType
    name: str
    status: str
    quantity: Decimal  # signed
    filled: Decimal


Schedule = tuple[int, int, int]  # when it was seen, the next settlement, ms between two of them


class Line:
    """The transport, which also remembers whether the last request was answered at all."""

    def __init__(self, transport: Transport) -> None:
        self.transport, self.answered = transport, False

    async def request(
        self, method: str, url: str, headers: Mapping[str, str], body: str | None, timeout: float
    ) -> tuple[int, bytes]:
        self.answered = False
        status, raw = await self.transport.request(method, url, headers, body, timeout)
        self.answered = status == 200
        return status, raw


@dataclass
class Exchange:
    rest: RestClient
    account: str  # the number of the account these orders are meant for
    listed: Mapping[str, feeds.Contract]
    in_time: bool = False
    proven: bool = field(default=False)  # by this key, in this process

    def __post_init__(self) -> None:
        self.line = Line(self.rest.transport)
        self.rest.transport = self.line
        self.schedules: dict[str, Schedule] = {}  # seen beside the last quotes

    def now(self) -> int:
        return to_ms(self.rest.clock.now()) + self.rest.clock_offset_ms

    # asking

    async def _ask(
        self, path: str, params: Mapping[str, Any], public: bool = False
    ) -> dict[str, Any]:
        reply = await self.rest.call("GET", path, params, public=public)
        if isinstance(reply, ExchangeError):
            raise Unclear(f"{path}: {reply.message}")
        return reply

    async def _rows(
        self, path: str, params: Mapping[str, Any], limit: int = 50, public: bool = False
    ) -> list[dict[str, Any]]:
        reply = await self.rest.pages(path, {**params, "limit": limit}, public=public)
        if isinstance(reply, ExchangeError):
            raise Unclear(f"{path}: {reply.message}")
        return reply

    async def check_clock(self) -> None:
        """Measure the exchange's time. Orders for new risk need it to agree with ours."""
        start = to_ms(self.rest.clock.now())
        self.in_time = False
        try:
            reply = await self._ask("/v5/market/time", {}, public=True)
            server = int(reply["result"]["timeNano"]) // 1_000_000
        except (Unclear, *BROKEN):
            return  # the last offset is kept
        end = to_ms(self.rest.clock.now())
        self.rest.clock_offset_ms = server - (start + end) // 2
        self.in_time = abs(self.rest.clock_offset_ms) + (end - start) // 2 <= CLOCK_LIMIT

    async def identify(self) -> str:
        """Whether this key belongs to the expected account and can only trade (L22).

        Only silence leaves an earlier proof as it was. Any answer that is not the whole proof
        takes it back, and one bad sign is enough whatever else is missing.
        """
        reply = await self.rest.call("GET", "/v5/user/query-api", {})
        if isinstance(reply, ExchangeError):
            busy = reply.message in [f"Bybit retCode={code}" for code in BUSY]
            if busy or not self.line.answered:
                return SILENT
            self.proven = False
            return VAGUE
        found = identity(reply["result"], self.account)
        self.proven = found == PROVEN
        return found

    # one look

    async def _holdings(self) -> Holdings:
        listing = {"category": "linear", "settleCoin": "USDT"}
        rows = await self._rows("/v5/position/list", listing, 200)
        wallets = await self._ask(
            "/v5/account/wallet-balance", {"accountType": "UNIFIED", "coin": "USDT"}
        )
        positions, unrealised, one_way = dict[str, pieces.Position](), ZERO, True
        try:
            for row in rows:
                size = number(row["size"])
                one_way = one_way and row["positionIdx"] == 0
                if not size:
                    continue
                if row["symbol"] in positions:
                    raise Odd("two positions of one contract")
                positions[row["symbol"]] = pieces.Position(
                    signed(size, row["side"]),
                    number(row["avgPrice"]),
                    number(row["markPrice"]),
                    maybe(row["liqPrice"]) or None,
                )
                unrealised += number(row["unrealisedPnl"])
            (account,) = wallets["result"]["list"]
            (coin,) = [c for c in account["coin"] if c["coin"] == "USDT"]
            wallet = number(coin["walletBalance"])
            if maybe(coin.get("borrowAmount")) or maybe(coin.get("spotBorrow")):
                raise Odd("the account has borrowed")
        except BROKEN as problem:
            raise Unclear(f"positions or wallet: {why(problem)}") from None
        return Holdings(positions, unrealised, wallet, free_margin(coin), one_way)

    async def look(self, since: int) -> Look:
        """Read everything between two equal answers about the holdings."""
        before = await self._holdings()
        for _ in range(LOOKS):
            at = self.now()
            stops = await self._stops()
            first = max(since, at - RECENT)
            fills, stopped = await self.fills(first, at)
            settlements, moved = await self._log(first, at)
            info = await self._ask("/v5/account/info", {})
            after = await self._holdings()
            if after.same(before):
                isolated = info["result"].get("marginMode") == "ISOLATED_MARGIN"
                return Look(at, after, stops, fills, stopped, settlements, moved, isolated, first)
            before = after
        raise Unclear("the account kept changing while it was read")

    async def _stops(self) -> tuple[pieces.Stop, ...]:
        asked = {"category": "linear", "settleCoin": "USDT", "orderFilter": "StopOrder"}
        rows = await self._rows("/v5/order/realtime", {**asked, "openOnly": 0})
        try:
            return tuple(stop_of(row) for row in rows)
        except BROKEN as problem:
            raise Unclear(f"stops: {why(problem)}") from None

    async def fills(self, since: int, until: int) -> tuple[tuple[ledger.Fill, ...], frozenset[str]]:
        asked = {"category": "linear", "settleCoin": "USDT", "startTime": since}
        rows = await self._rows("/v5/execution/list", {**asked, "endTime": until}, 100)
        try:
            kept = [r for r in rows if r["execType"] != "Funding"]  # the log has the settlements
            fills = sorted((fill_of(r) for r in kept), key=lambda f: (f.seq, f.id))
            stops = {r["orderId"] for r in kept if r.get("stopOrderType") == "StopLoss"}
        except BROKEN as problem:
            raise Unclear(f"executions: {why(problem)}") from None
        return tuple(fills), frozenset(stops)

    async def _log(
        self, since: int, until: int
    ) -> tuple[tuple[ledger.Funding, ...], dict[str, Decimal]]:
        """Settlements and money that came or went. Any other change shows as a difference."""
        asked = {"accountType": "UNIFIED", "currency": "USDT", "startTime": since}
        rows = await self._rows("/v5/account/transaction-log", {**asked, "endTime": until})
        settlements, moved = [], {}
        try:
            for row in rows:
                if row["type"] == "SETTLEMENT":
                    settlements.append(settlement_of(row))
                elif row["type"] in ("TRANSFER_IN", "TRANSFER_OUT"):
                    moved[row["id"]] = number(row["change"])
        except BROKEN as problem:
            raise Unclear(f"the account's log: {why(problem)}") from None
        return tuple(sorted(settlements, key=lambda f: (f.at, f.id))), moved

    # single orders

    async def _order(self, symbol: str, name: Mapping[str, str]) -> dict[str, Any] | None:
        """One order by its number, wherever it is kept by now. None: it is not shown."""
        asked = {"category": "linear", "symbol": symbol, **name}
        ended = {"orderStatus": "Cancelled,Rejected,Deactivated"}  # left out unless named
        for path, more in (("realtime", {}), ("history", {}), ("history", ended)):
            rows = await self._rows(f"/v5/order/{path}", {**asked, **more})
            if rows:
                ((key, value),) = name.items()
                if len(rows) != 1 or rows[0].get(key) != value or rows[0].get("symbol") != symbol:
                    raise Unclear("the exchange answered about another order")
                return rows[0]
        return None

    async def ended(self, order: live.Order) -> tuple[bool, Decimal | None]:
        """Whether the order is shown, and what was filled if it has ended.

        That it is not shown proves nothing: it may still be on its way (D54).
        """
        row = await self._order(order.symbol, {"orderLinkId": order.id})
        if row is None:
            return False, None
        try:
            if signed(number(row["qty"]), row["side"]) != order.quantity:
                raise Odd("another quantity")
            if row["orderStatus"] in OPEN:
                return True, None
            if row["orderStatus"] not in DONE:
                raise Odd("an unknown status")
            return True, signed(number(row["cumExecQty"]), row["side"])
        except BROKEN as problem:
            raise Unclear(f"{order.id}: {why(problem)}") from None

    async def stop(self, symbol: str, order_id: str) -> pieces.Stop | None:
        """A stop order that is over by now, as it was."""
        row = await self._order(symbol, {"orderId": order_id})
        try:
            return None if row is None else stop_of(row)
        except BROKEN as problem:
            raise Unclear(f"{order_id}: {why(problem)}") from None

    async def placed(self, symbol: str, order_id: str) -> Placed | None:
        """An order that this desk has not sent. None: it is not shown."""
        row = await self._order(symbol, {"orderId": order_id})
        if row is None:
            return None
        try:
            return Placed(
                int(row["createdTime"]),
                str(row["orderType"]),
                str(row.get("createType") or ""),
                str(row.get("stopOrderType") or ""),
                str(row.get("orderLinkId") or ""),
                str(row["orderStatus"]),
                signed(number(row["qty"]), row["side"]),
                signed(number(row["cumExecQty"]), row["side"]),
            )
        except BROKEN as problem:
            raise Unclear(f"{order_id}: {why(problem)}") from None

    async def open_orders(self) -> tuple[Open, ...]:
        """Everything that is open, whatever its kind: without a filter nothing is left out."""
        asked = {"category": "linear", "settleCoin": "USDT", "openOnly": 0}
        rows = await self._rows("/v5/order/realtime", asked)
        try:
            return tuple(
                Open(
                    str(r["orderId"]),
                    str(r.get("orderLinkId") or ""),
                    str(r.get("orderType") or ""),
                    stop_of(r),
                )
                for r in rows
            )
        except BROKEN as problem:
            raise Unclear(f"open orders: {why(problem)}") from None

    async def count_orders(self) -> int:
        """Open orders of any kind, before an account is taken over (L3)."""
        return len(await self.open_orders())

    # contracts and prices

    async def holding(self, symbol: str) -> tuple[Decimal, Decimal]:
        """The quantity and the leverage setting of one contract, now."""
        rows = await self._rows("/v5/position/list", {"category": "linear", "symbol": symbol}, 200)
        try:
            real = [r for r in rows if not blank(r)] or rows[:1]
            (row,) = real
            if row["symbol"] != symbol or row["positionIdx"] != 0:
                raise Odd("not a one-way position of this contract")
            size = number(row["size"])
            return signed(size, row["side"]) if size else ZERO, number(row["leverage"])
        except BROKEN as problem:
            raise Unclear(f"{symbol}: {why(problem)}") from None

    async def contract(self, symbol: str, value: Decimal) -> live.Contract:
        """Today's limits, for a position of up to `value`. Only the registered listing trades."""
        asked = {"category": "linear", "symbol": symbol}
        products = await self._rows("/v5/market/instruments-info", asked, public=True)
        risks = (await self._ask("/v5/market/risk-limit", asked, public=True))["result"]["list"]
        _, leverage = await self.holding(symbol)
        try:
            (row,) = products
            if row["symbol"] != symbol or any(r["symbol"] != symbol for r in risks):
                raise Odd("another contract")
            tiers = sorted(
                (number(r["riskLimitValue"]), number(r["maintenanceMargin"])) for r in risks
            )
            mmr = next((mmr for top, mmr in tiers if top >= value), None)
            return contract_of(row, self.listed.get(symbol), mmr, leverage)
        except BROKEN as problem:
            raise Unclear(f"{symbol}: {why(problem)}") from None

    async def quote(self, symbol: str) -> live.Quote | None:
        asked = {"category": "linear", "symbol": symbol}
        try:
            reply = await self._ask("/v5/market/tickers", asked, public=True)
            (row,) = reply["result"]["list"]
            at, now = int(reply["time"]), self.now()
            if row["symbol"] != symbol or at - now > CLOCK_LIMIT:
                return None
            quote = live.Quote(number(row["lastPrice"]), number(row["markPrice"]), min(at, now))
        except (Unclear, *BROKEN):
            return None
        try:
            plan = schedule_of(row, at)
        except BROKEN:
            return quote  # the price is good all the same
        if plan is not None:
            self.schedules[symbol] = plan
        return quote

    async def rate(self, symbol: str, at: int) -> tuple[Decimal, Decimal] | None:
        """The published settlement of this exact moment and its mark price; None without one."""
        asked = {"category": "linear", "symbol": symbol}
        rows = await self._rows(
            "/v5/market/funding/history", {**asked, "startTime": at - 1, "endTime": at}, public=True
        )
        try:
            rates = [r["fundingRate"] for r in rows if int(r["fundingRateTimestamp"]) == at]
            if not rates:
                return None
            reply = await self._ask(
                "/v5/market/mark-price-kline",
                {**asked, "interval": "1", "start": at, "end": at, "limit": 1},
                public=True,
            )
            (bar,) = reply["result"]["list"]
            if int(bar[0]) != at:
                raise Odd("no mark price of that minute")
            return number(rates[0]), number(bar[1])
        except BROKEN as problem:
            raise Unclear(f"{symbol} settlement: {why(problem)}") from None

    async def schedule(self, symbol: str) -> Schedule | None:
        """The settlements as they are planned now. None: an answer that names no plan."""
        reply = await self._ask(
            "/v5/market/tickers", {"category": "linear", "symbol": symbol}, public=True
        )
        try:
            (row,) = reply["result"]["list"]
            if row["symbol"] != symbol:
                raise Odd("another contract")
            return schedule_of(row, int(reply["time"]))
        except BROKEN as problem:
            raise Unclear(f"{symbol} schedule: {why(problem)}") from None

    # what changes something: sent once, whatever comes back

    async def _tell(self, path: str, body: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
        reply = await self.rest.call("POST", path, body)
        if not isinstance(reply, ExchangeError):
            return SENT, reply["result"]
        if reply.message.endswith("retCode=34040"):
            return SAME, {}  # the stop already stands there
        return REFUSED if reply.code is ErrorCode.REJECTED else UNKNOWN, {}

    async def send(self, order: live.Send) -> str:
        body: dict[str, Any] = {
            "category": "linear",
            "symbol": order.symbol,
            "orderLinkId": order.id,
            "side": "Buy" if order.quantity > 0 else "Sell",
            "qty": f"{abs(order.quantity):f}",
            "orderType": "Market",
            "timeInForce": "IOC",
            "positionIdx": 0,
        }
        if order.reduce_only:
            body["reduceOnly"] = True
        elif order.stop is None:
            return REFUSED  # nothing may grow without its stop
        else:
            body |= {"stopLoss": f"{order.stop:f}", **FULL}
        told, result = await self._tell("/v5/order/create", body)
        if told == SAME:
            return UNKNOWN  # no answer to an order
        if told == SENT and (result.get("orderLinkId") != order.id or not result.get("orderId")):
            return UNKNOWN
        return told

    async def set_stop(self, change: live.SetStop) -> str:
        """Move or place the one stop of the whole position. Nothing is cancelled for it.

        SAME when the exchange says that it already stands there.
        """
        body = {"category": "linear", "symbol": change.symbol, "positionIdx": 0}
        told, _ = await self._tell(
            "/v5/position/trading-stop", {**body, "stopLoss": f"{change.price:f}", **FULL}
        )
        return told


FULL = {"tpslMode": "Full", "slOrderType": "Market", "slTriggerBy": "LastPrice"}


# --- rows -----------------------------------------------------------------------------------


def blank(row: Mapping[str, Any]) -> bool:
    """The empty row that the demo account was seen to add beside the real one."""
    return (
        row.get("positionStatus") == ""
        and row.get("side") == ""
        and row.get("positionIdx") == 0
        and not number(row["size"])
    )


def identity(who: Mapping[str, Any], account: str) -> str:
    """Another account or a forbidden right counts at once, a missing part proves nothing."""
    rights = who.get("permissions")
    rights = rights if isinstance(rights, dict) else {}
    number, reads, trade = who.get("userID"), who.get("readOnly"), rights.get("ContractTrade")
    if number is not None and str(number) != account:
        return FOREIGN
    if rights.get("Wallet") or reads:  # neither withdrawals nor transfers
        return FOREIGN
    if type(number) is not int or type(reads) is not int or rights.get("Wallet") != []:
        return VAGUE
    if not isinstance(trade, list) or any(not isinstance(r, str) for r in trade):
        return VAGUE
    return PROVEN if {"Order", "Position"} <= set(trade) else FOREIGN


def free_margin(coin: Mapping[str, Any]) -> Decimal | None:
    """The documented balance for new isolated positions. An empty part leaves it unknown."""
    try:
        parts = [number(coin[k]) for k in ("totalPositionIM", "totalOrderIM", "locked", "bonus")]
        return number(coin["walletBalance"]) - sum(parts, ZERO)
    except BROKEN:
        return None


def stop_of(row: Mapping[str, Any]) -> pieces.Stop:
    """Only what the order states itself. What it leaves empty stays empty."""
    size = maybe(row.get("qty"))
    return pieces.Stop(
        row["orderId"],
        row["symbol"],
        signed(size, row["side"]) if size else None,
        maybe(row.get("triggerPrice")),
        row.get("stopOrderType") or None,
        row.get("tpslMode") or None,
        row.get("triggerBy") or None,
        {1: True, 2: False}.get(row.get("triggerDirection", 0)),
        row["orderStatus"] == "Untriggered",
    )


def contract_of(
    row: Mapping[str, Any], known: feeds.Contract | None, mmr: Decimal | None, leverage: Decimal
) -> live.Contract:
    lot, ends = row["lotSizeFilter"], int(row["deliveryTime"] or 0)
    return live.Contract(
        small.Spec(
            number(lot["qtyStep"]),
            number(lot["minOrderQty"]),
            maybe(lot.get("minNotionalValue")) or small.DEFAULT_NOTIONAL,
            number(lot["maxMktOrderQty"]),
        ),
        number(row["priceFilter"]["tickSize"]),
        mmr,
        (leverage, leverage),
        row["status"] == "Trading"
        and known is not None
        and not known.end_ms
        and feeds.matches(known, row),
        ends or None,
    )


def fill_of(row: Mapping[str, Any]) -> ledger.Fill:
    """An execution. One that is no trade of an order keeps a name that nobody owns (L17).

    A stop loss goes by the exchange's own number: that is how the stop itself is known.
    """
    if row.get("feeCurrency") not in (None, "", "USDT"):
        raise Odd("a fee in another currency")
    trade, stop = row["execType"] == "Trade", row.get("stopOrderType") == "StopLoss"
    if type(row["seq"]) is not int:
        raise Odd("an execution without its place")
    return ledger.Fill(
        row["execId"],
        row["seq"],
        int(row["execTime"]),
        row["symbol"],
        (row["orderId"] if stop else row.get("orderLinkId") or row["orderId"])
        if trade
        else f"{row['execType']}:{row['execId']}",
        signed(number(row["execQty"]), row["side"]),
        number(row["execPrice"]),
        number(row["execFee"]),
    )


def schedule_of(row: Mapping[str, Any], seen: int) -> Schedule | None:
    coming, every = row.get("nextFundingTime"), row.get("fundingIntervalHour")
    if coming in (None, "", "0") or every in (None, "", "0"):
        return None
    plan = seen, int(coming), int(every) * live.HOUR
    if min(plan) <= 0:
        raise Odd("no possible time of a settlement")
    return plan


def settlement_of(row: Mapping[str, Any]) -> ledger.Funding:
    """The log turns the rate around for a short position; the books want the published one."""
    rate = signed(Decimal(1), row["side"]) * number(row["feeRate"])
    at = int(row["transactionTime"])
    paid = number(row["funding"])
    return ledger.Funding(row["id"], at, row["symbol"], rate, number(row["tradePrice"]), paid)


def registered(path: Path) -> dict[str, feeds.Contract]:
    return {c.symbol: c for c in feeds.load_contracts(path)}
