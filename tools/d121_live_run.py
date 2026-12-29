"""Runs the D121 live desk against the demo account (M2-22e, PR 2).

    begin     take over an empty demo account and fix the first Monday
    activate  allow new risk for exactly these values and this code
    run       look, decide, save, send; protection goes on even while new risk is locked
    pause, unpause, absent ORDER   leave a wish for the running program
    finish    after a pause: sell everything, prove that the account is empty and end for good
    test-alerts   send three marked examples the way real alerts go

The configuration file has to name every value (K1-K12): there are no defaults. Only `begin` and
`run` open a connection, and only to the demo account.
"""

import argparse
import asyncio
import hashlib
import json
import sqlite3
import sys
from collections.abc import Awaitable, Callable, Coroutine, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import UTC, datetime
from decimal import Decimal
from functools import partial
from pathlib import Path
from typing import Any, cast

import aiohttp
import d121_feed as feeds
import d121_live as live
import d121_live_books as ledger
import d121_live_bybit as bybit
import d121_live_guard as guard
import d121_live_orders as pieces
import d121_live_targets as targets
import d121_record as record
import d121_rules as rules

from richletsgo.exchange.bybit import rest
from richletsgo.exchange.bybit.gateway import BybitGateway
from richletsgo.exchange.bybit.rest import AiohttpTransport, RestClient, Transport
from richletsgo.exchange.bybit.streams import AiohttpSockets, SocketFactory, StreamRunner
from richletsgo.keystore import KeyStore, windows_backend
from richletsgo.notify.bot import Bot, BotClient, BotError

ZERO = Decimal(0)
LAG = 10_000  # the exchange's lists may trail its trades by this much
OVERLAP = 300_000  # read again before the last known moment
SHOWN = 10_000  # an accepted order that is not shown for this long counts as unanswered
PLANS = 6  # changes of a settlement plan that are remembered
SETTLED = 600_000  # after this, an hour without a published rate had no settlement
QUICK, CALM = 1.0, 5.0  # seconds between looks
FRESH, STALE = 60_000, 600_000  # age of contract limits inside and outside the window
TOKEN = "richletsgo/telegram-bot"
DOWN = "the private stream is down"
AGAIN = "works again: "
WISHES = ("pause", "unpause", "absent", "finish", "test-alerts")
CODE = (*record.FROZEN, "tools/d121_live*.py")

Signal = targets.Targets | targets.Missing


# --- configuration --------------------------------------------------------------------------


@dataclass(frozen=True)
class Config:
    account: str
    capital: Decimal
    rounding: Decimal
    decision: str  # number of the decision that allows these values
    limits: live.Limits
    telegram_chat: int | None
    status: Path  # of the registered recorder, only read
    inputs: Path
    data: Path  # this program's own folder

    def fingerprint(self) -> str:
        """Another account, value, decision or version of the code locks new risk (L23)."""
        body = {k: v for k, v in asdict(self).items() if not isinstance(v, Path)}
        del body["telegram_chat"]
        body |= {"env": bybit.ENV, "code": code()}
        return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()


def code() -> str:
    found = sorted({p for name in CODE for p in record.ROOT.glob(name)})
    found += sorted(Path(rest.__file__).parent.glob("*.py"))  # the package that is really in use
    text = b"".join(p.read_bytes().replace(b"\r\n", b"\n") for p in found)
    return hashlib.sha256(text).hexdigest()


def exactly(body: Any, names: set[str], what: str) -> dict[str, Any]:
    if not isinstance(body, dict) or set(body) != names:
        given = set(body) if isinstance(body, dict) else set()
        wrong = ", ".join(sorted(given ^ names))
        raise SystemExit(f"{what}: every value has to be named, no more and no fewer ({wrong})")
    return body


def money(value: Any) -> Decimal:
    if not isinstance(value, str) or not Decimal(value).is_finite():
        raise ValueError(f"{value!r} is not an amount in quotes")
    return Decimal(value)


def whole(value: Any) -> int:
    if type(value) is not int:
        raise ValueError(f"{value!r} is not a whole number")
    return value


def read_config(path: Path) -> Config:
    """Nothing is filled in: a value that is not named stops the program."""
    names = {f.name for f in fields(Config)}
    body = exactly(json.loads(path.read_text("utf-8")), names, "configuration")
    given = exactly(body["limits"], {f.name for f in fields(live.Limits)}, "limits")
    try:
        values: dict[str, Any] = {}
        for name, value in given.items():
            if name in ("daily_basis", "on_fall"):
                values[name] = value
            elif name == "quote_age":
                values[name] = whole(value)
            elif value is None and name in ("outage", "shares", "rest"):
                values[name] = None  # an exception the user has written down
            elif name == "outage":
                values[name] = whole(value)
            elif name == "shares":
                values[name] = {k: money(v) for k, v in value.items()}
            elif name == "rest":
                pause = exactly(value, {f.name for f in fields(live.Rest)}, "rest")
                values[name] = live.Rest(**{k: whole(v) for k, v in pause.items()})
            else:
                values[name] = money(value)
        account, decision, chat = body["account"], body["decision"], body["telegram_chat"]
        if not (isinstance(account, str) and account.isdigit() and isinstance(decision, str)):
            raise ValueError("the account or the decision is missing")
        places = {k: path.resolve().parent / body[k] for k in ("status", "inputs", "data")}
        return Config(
            account=account,
            capital=money(body["capital"]),
            rounding=money(body["rounding"]),
            decision=decision,
            limits=live.Limits(**values),
            telegram_chat=None if chat is None else whole(chat),
            **places,
        )
    except (ArithmeticError, AttributeError, TypeError, ValueError, rules.Hold) as problem:
        raise SystemExit(f"configuration: {problem}") from None


# --- the file -------------------------------------------------------------------------------


@dataclass
class Link:
    """What the connection has to remember beside the desk's own state."""

    begun: int
    known: int  # executions and the log are complete up to here
    rated: int  # last hour whose cancelled-out holdings were noted in `owed`
    moved: dict[str, str] = field(default_factory=dict)  # deposits and withdrawals
    unsure: dict[str, int] = field(default_factory=dict)  # stop changes without an answer
    owed: dict[str, bool] = field(default_factory=dict)  # unknown between the books; surely due?
    again: dict[str, int] = field(default_factory=dict)  # changed by a late fill from this hour on
    plans: dict[str, list[list[int]]] = field(default_factory=dict)  # first and last seen, plan
    due: dict[str, list[int]] = field(default_factory=dict)  # settlements that a plan has named
    apart: int = 0  # since when an execution may be missing, as the positions differ
    absent: dict[str, int] = field(default_factory=dict)  # sent, but the user found no such order
    asked: dict[str, list[tuple[str, int]]] = field(default_factory=dict)  # stop price, last fill
    sent: dict[str, int] = field(default_factory=dict)  # orders not yet explained by their fills
    wish: int = 0  # the last one that was carried out
    down: dict[str, int] = field(default_factory=dict)  # failures that the user was told about
    finish: int = 0  # when the user's wish to give the account back was accepted
    emptied: int = 0  # when the account was then proven empty; this file is over


SCHEMA = """
create table if not exists identity(id int primary key, env text, account text,
  purpose text);
create table if not exists kept(name text primary key, body text);
create table if not exists sent(id text primary key, at int, symbol text, quantity text,
  kind text, reduce_only int, stop text, last text, mark text, quoted int, answer text);
create table if not exists alerts(id integer primary key, at int, urgent int, text text, told int,
  test int default 0);
create table if not exists wishes(id integer primary key, at int, what text, answer text);
"""


class Store:
    """The desk's file. It belongs to one account of one environment for good (L22).

    It also has one purpose: the ordinary desk never goes on with a check, nor the other way.
    """

    def __init__(self, path: Path, account: str, purpose: str = "run") -> None:
        self.purpose, mine = purpose, (bybit.ENV, account, purpose)
        self.db = sqlite3.connect(path, timeout=5)
        self.db.execute("pragma synchronous=full")
        self.db.executescript(SCHEMA)
        row = self.db.execute("select env, account, purpose from identity").fetchone()
        if row is None:
            with self.db:
                self.db.execute("insert into identity values(0, ?, ?, ?)", mine)
        elif row != mine:
            raise SystemExit("this file belongs to another account or was made for something else")
        self._last: dict[str, str] = {}

    def load(self) -> tuple[live.State, Link] | None:
        kept = dict(self.db.execute("select name, body from kept").fetchall())
        if not kept:
            return None
        return live.restore(kept["desk"]), Link(**json.loads(kept["link"]))

    def save(self, state: live.State, link: Link, granted: str = "") -> None:
        """With `granted`, the answer to the last wish is kept together with what it changed."""
        now = {"desk": live.save(state), "link": json.dumps(asdict(link))}
        if now != self._last or granted:
            with self.db:
                self.db.executemany("insert or replace into kept values(?, ?)", now.items())
                if granted:
                    row = (granted, link.wish)
                    self.db.execute("update wishes set answer = ? where id = ?", row)
            self._last = now

    def note(self, order: live.Send, kind: str, at: int, quote: live.Quote | None) -> None:
        """What an order was meant to be, beside its real executions (L4, L24)."""
        seen = (str(quote.last), str(quote.mark), quote.at) if quote else (None, None, None)
        stop = None if order.stop is None else str(order.stop)
        row = (order.id, at, order.symbol, str(order.quantity), kind, order.reduce_only, stop)
        with self.db:
            self.db.execute(f"insert into sent values({', '.join('?' * 11)})", (*row, *seen, None))

    def answer(self, order: str, told: str) -> None:
        with self.db:
            self.db.execute("update sent set answer = ? where id = ?", (told, order))

    def told_about(self, order: str) -> str:
        """The answer that was kept for an order; empty when there is none."""
        row = self.db.execute("select answer from sent where id = ?", (order,)).fetchone()
        return str(row[0] or "") if row else ""

    def alert(self, at: int, alert: live.Alert, test: bool = False) -> None:
        with self.db:
            row = (at, alert.urgent, alert.text, test)
            self.db.execute("insert into alerts(at, urgent, text, test) values(?, ?, ?, ?)", row)

    def untold(self) -> tuple[int, int, str] | None:
        found = self.db.execute(
            "select id, urgent, text from alerts where told is null order by id limit 1"
        ).fetchone()
        return cast(tuple[int, int, str] | None, found)

    def told(self, alert: int, at: int) -> None:
        with self.db:
            self.db.execute("update alerts set told = ? where id = ?", (at, alert))

    def wish(self, what: str, at: int) -> None:
        with self.db:
            self.db.execute("insert into wishes(at, what) values(?, ?)", (at, what))

    def wishes(self, after: int) -> list[tuple[int, str]]:
        found = self.db.execute("select id, what from wishes where id > ? order by id", (after,))
        return found.fetchall()


@contextmanager
def alone(folder: Path) -> Iterator[None]:
    """One program per folder. Windows lets go of the lock when the program ends in any way."""
    db = sqlite3.connect(folder / "lock.sqlite", timeout=0)
    try:
        db.execute("begin exclusive")
    except sqlite3.OperationalError:
        db.close()
        raise SystemExit("this account already has a running program") from None
    try:
        yield
    finally:
        db.close()


# --- one round ------------------------------------------------------------------------------


class Watcher:
    """The private stream only says that something happened. What it was, is asked for."""

    def __init__(self, rest: RestClient) -> None:
        self.rest, self.up, self.wake = rest, False, asyncio.Event()

    def stream_state(self, connected: bool) -> None:
        self.up = connected
        self.wake.set()

    def synchronized(self, success: bool) -> None:
        pass  # every look asks the account anew before anything is sent

    async def check_settings(self) -> bool:
        return True

    async def check_clock(self) -> bool:
        return True

    async def synchronize(self) -> bool:
        return True

    async def on_private_message(self, message: dict[str, Any]) -> None:
        self.wake.set()


class Runner:
    def __init__(
        self,
        config: Config,
        store: Store,
        exchange: bybit.Exchange,
        watcher: Watcher,
        signal: Callable[[int], Signal],
        others: Callable[[], str],
    ) -> None:
        """`others` says why another program may use this account; empty when none can."""
        kept = store.load()
        if kept is None:
            raise SystemExit("this account was not taken over yet; use begin")
        state, self.link = kept
        if self.link.emptied:
            raise SystemExit("this account was given back; begin again in a new folder")
        self.config, self.store, self.exchange, self.watcher = config, store, exchange, watcher
        self.signal, self.limits, self.others = signal, config.limits, others
        self.intruder, self.guarded = "", -guard.LOOK
        self.foreign = ""  # an open order that is not ours, by the exchange's number
        self.desk = live.Desk(config.limits, bybit.ENV, config.fingerprint(), state, exchange.now())
        self.contracts: dict[str, tuple[int, live.Contract]] = {}
        self.clocked = -FRESH
        self._heard = True  # the user's commands
        self.failing: dict[str, int] = {}  # since when something has not worked
        self.empty = 0  # since when nothing is left, while the account is given back
        for order in self.desk.pending():
            if order.final is None and self._left(order):
                self.desk.lose(order.id)  # it may have left just before the program ended
            elif order.final is None:
                self.desk.finish(order.id, ZERO)  # saved with another one, and never sent

    def _left(self, order: live.Order) -> bool:
        """Whether it may have reached the exchange, so that only the exchange can end it."""
        return order.lost or order.id in self.link.sent

    def alert(self, text: str, urgent: bool = True) -> None:
        self.tell([live.Alert(text, urgent)])

    def tell(self, alerts: list[live.Alert]) -> None:
        for alert in alerts:
            print(datetime.now(UTC).isoformat()[:19], "URGENT" if alert.urgent else "", alert.text)
            try:
                self.store.alert(self.exchange.now(), alert)
            except sqlite3.Error:
                print("the alert could not be saved", file=sys.stderr)

    def _book(self, name: str, work: Callable[[], None]) -> None:
        """What contradicts the books stops new risk until somebody has looked at it."""
        try:
            work()
        except rules.Hold as hold:
            self.desk.state.strange[name] = str(hold)

    # looking

    async def tick(self) -> bool:
        """One look and what follows from it. True when the next one should come soon."""
        exchange, desk = self.exchange, self.desk
        if exchange.now() - self.clocked >= FRESH:
            await exchange.check_clock()
            self.clocked = exchange.now()
        if not exchange.proven:
            self._doubt(await exchange.identify())
        look = await self._look() if exchange.proven else None
        self._heard = await self._wishes(look)
        self._alone()
        self._failing(look)
        signal = self.signal(exchange.now())
        facts = await self._facts(look, signal)
        facts = replace(facts, compared=await self._orders(look))
        self._before(look)
        now = exchange.now()
        try:
            actions = desk.step(now, facts, signal)
        except (rules.Hold, ArithmeticError, LookupError, ValueError) as problem:
            shown = str(problem) if isinstance(problem, rules.Hold) else guard.where(problem)
            text = f"the desk stopped: {shown}"
            self.tell(desk_warning(desk, "step", text, now))
            actions = self._protective(desk.out)
        self.tell([a for a in actions if isinstance(a, live.Alert)])
        for action in actions:
            if isinstance(action, live.Send):
                await self._send(action, facts.quotes.get(action.symbol))
            elif isinstance(action, live.SetStop):
                await self._set_stop(action)
        await self._give_back(look)
        self._save()
        waiting = desk.pending() or desk.state.watch or desk.state.cleaning
        return bool(waiting or any(not isinstance(a, live.Alert) for a in actions))

    def _protective(self, out: list[live.Action]) -> list[live.Action]:
        """What the desk had already decided for the account's safety. Nothing else goes out."""
        kept = [a for a in out if not (isinstance(a, live.Send) and self._strategic(a.id))]
        for order in self.desk.pending():
            if order.final is None and not self._left(order) and not kept_id(kept, order):
                self.desk.finish(order.id, ZERO)
        going = {a.symbol for a in kept if isinstance(a, live.Send)}
        return [a for a in kept if not (isinstance(a, live.SetStop) and a.symbol in going)]

    def _alone(self) -> None:
        """New risk is paused when the Trader may be back. Only the user ends that pause."""
        now = self.exchange.now()
        if now - self.guarded >= guard.LOOK:
            self.guarded = now
            try:
                self.intruder = self.others()
            except Exception as problem:  # whatever it is, nothing is known now
                self.intruder = f"the services cannot be read: {type(problem).__name__}"
        if self.intruder:
            self.desk.state.paused = True
            text = f"{self.intruder}; new risk is paused until you unpause it"
            self.tell(desk_warning(self.desk, "others", text, now))

    def _before(self, look: bybit.Look | None) -> None:
        """The last word before anything is decided. Only the demo check has one."""

    def _closed(self) -> str:
        """Why new risk is over for good in this file, whatever the user asks for."""
        return "the account is being given back" if self.link.finish else ""

    async def _orders(self, look: bybit.Look | None) -> bool:
        """Whether every open order was compared with ours. One of somebody else pauses new risk.

        It is never cancelled here. Only the user ends that pause.
        """
        if look is None:
            return False
        try:
            rows = await self.exchange.open_orders()
        except bybit.Unclear as problem:
            print("no clear answer:", problem, file=sys.stderr)
            return False
        self.foreign = next((row.id for row in rows if not self._ours(row)), "")
        if self.foreign:
            self.desk.state.paused = True
            text = "an open order is not ours; new risk is paused until you unpause it"
            self.tell(desk_warning(self.desk, "foreign order", text, self.exchange.now()))
        return True

    def _ours(self, row: bybit.Open) -> bool:
        """By its name, or as a stop that is known or stands where this desk has asked for one.

        Its execution may be listed later than the stop itself, so an order that is still open
        counts too. Whether a stop covers the position is not asked here.
        """
        state, stop = self.desk.state, row.stop
        if row.name:
            return row.name in state.orders
        if row.id in state.stop_ids:
            return True
        asked = self._asked(stop.symbol)[1] | {o.stop for o in self.desk.pending(stop.symbol)}
        kind = (stop.kind, stop.mode, stop.trigger)
        return kind == ("StopLoss", "Full", "LastPrice") and stop.price in asked - {None}

    def _doubt(self, who: str) -> None:
        """What the exchange said about the key, when it said something and it was no proof."""
        text = {
            bybit.FOREIGN: "the key belongs to another account or may do more than trade",
            bybit.VAGUE: "the answer about the key is not complete; nothing is sent with it",
        }.get(who)
        if text:
            self.tell(desk_warning(self.desk, who, text, self.exchange.now()))

    def _failing(self, look: bybit.Look | None) -> None:
        """Say so when new risk has been held back for a minute by the connection itself."""
        now = self.exchange.now()
        modes = look is None or (look.isolated and look.holdings.one_way)
        for name, works in (
            (DOWN, self.watcher.up),
            ("the clock differs from the exchange's or cannot be compared", self.exchange.in_time),
            ("the account is not one-way with isolated margin", modes),
            ("the account cannot be proven", self.exchange.proven),
        ):
            if works:
                self.failing.pop(name, None)
                if self.link.down.pop(name, None) is not None:  # also after a restart
                    self.alert(AGAIN + name, False)
            elif now - self.failing.setdefault(name, now) >= live.REPEAT:
                self.tell(desk_warning(self.desk, name, name, now))
                self.link.down.setdefault(name, now)

    def _strategic(self, order: str) -> bool:
        return self.desk.journal.owners[order] in ledger.STRATEGIES

    def _since(self) -> tuple[int, int]:
        """From where on executions are read: ordinarily, and for what is still unexplained.

        An execution can appear late. While an order lacks some, or the positions differ, they
        are read from that time on, however long it takes.
        """
        link, now = self.link, self.exchange.now()
        usual = max(link.begun, link.known - OVERLAP)
        link.absent = {k: at for k, at in link.absent.items() if now - at < bybit.RECENT}
        open_since = [at - LAG for at in (*link.sent.values(), *link.absent.values())]
        open_since += [link.apart] if link.apart else []
        return usual, max(link.begun, min([usual, *open_since]))

    async def _look(self) -> bybit.Look | None:
        """Read the account and book what is new."""
        desk, link, exchange = self.desk, self.link, self.exchange
        try:
            await self._ends()
            usual, since = self._since()
            look = await exchange.look(since)
        except bybit.Unclear as problem:
            print("no clear answer:", problem, file=sys.stderr)
            return None
        for fill in look.fills:
            if desk.journal.fills.get(fill.id) != fill:
                await self._adopt(fill, look.stopped)
                self._record(fill)
        for paid in look.settlements:
            if desk.journal.fundings.get(paid.id) != paid:
                self._book(paid.id, partial(desk.settle, paid))
        link.moved |= {k: str(v) for k, v in look.moved.items()}
        for name in list(link.sent):
            order = desk.state.orders[name]
            if order.final is not None and desk.journal.filled(name) == order.final:
                del link.sent[name]
        held = look.holdings.positions
        differ = any(
            desk.books.position(s) != (held[s].quantity if s in held else ZERO)
            for s in {*held, *desk.books.net}
        )
        link.apart = (link.apart or usual) if differ else 0
        if look.first <= usual:
            link.known = max(link.known, look.at - LAG)
        else:
            text = "executions older than a week cannot be read any more; the books have a gap"
            self.tell(desk_warning(desk, "gap", text, exchange.now()))
        for symbol, at in list(link.unsure.items()):
            if look.at > at + 2 * bybit.WINDOW:  # by now it was carried out or never will be
                del link.unsure[symbol]
        try:
            await self._rates()
        except rules.Hold as hold:  # the desk itself says what is wrong with the books
            print("no settlements:", hold, file=sys.stderr)
        return look

    async def _ends(self) -> None:
        """Ask about every order whose end is unknown. It is never sent again.

        Without an answer the order stays open, and everything else goes on: what it has filled
        is seen in the account, whatever is known about the order itself.
        """
        orders = [o for o in self.desk.pending() if o.final is None]
        await asyncio.gather(*(self._end(o) for o in orders))

    async def _end(self, order: live.Order) -> None:
        try:
            shown, filled = await self.exchange.ended(order)
        except bybit.Unclear as problem:
            print("no clear answer:", problem, file=sys.stderr)
            return
        if filled is not None:
            self._book(order.id, partial(self.desk.finish, order.id, filled))
        elif not order.lost and not shown:
            if self.exchange.now() - self.link.sent.get(order.id, 0) >= SHOWN:
                self.desk.lose(order.id)
                self.alert(f"{order.id} was accepted but is not shown")

    def _record(self, fill: ledger.Fill) -> None:
        order = self.desk.state.orders.get(fill.order)
        over, link = order is not None and order.final is not None, self.link
        self._book(fill.id, partial(self.desk.record, fill, self.exchange.now()))
        first = feeds.hour_of(fill.at) + 1
        if fill.id in self.desk.journal.fills and first <= link.rated:
            link.again[fill.symbol] = min(first, link.again.get(fill.symbol, first))
        if over and order is not None and order.final is None:
            link.sent[order.id] = min(fill.at, link.absent.pop(order.id, fill.at))
            self.alert(f"{order.id} was over but has an execution; it is looked up again")

    async def _adopt(self, fill: ledger.Fill, stopped: frozenset[str]) -> None:
        """A stop can fire before any look has seen it. It is ours if nothing about it differs.

        Otherwise, or without an answer, its execution stays unexplained and holds back new risk
        (L17); the next look asks again.
        """
        if fill.order not in stopped or fill.order in self.desk.state.stop_ids:
            return
        try:
            stop = await self.exchange.stop(fill.symbol, fill.order)
        except bybit.Unclear as problem:
            print("no clear answer:", problem, file=sys.stderr)
            return
        held, prices = self._asked(fill.symbol, fill.seq)
        if (
            stop is not None
            and (stop.kind, stop.mode, stop.trigger) == ("StopLoss", "Full", "LastPrice")
            and stop.quantity is not None
            and held * fill.quantity < 0
            and held * stop.quantity < 0
            and abs(fill.quantity) <= abs(stop.quantity) <= abs(held)
            and stop.rises is (held < 0)
            and stop.price in prices
        ):
            self.desk.know_stop(fill.order, fill.symbol)

    def _asked(self, symbol: str, until: int | None = None) -> tuple[Decimal, set[Decimal]]:
        """The position, or the one before an execution, and the stops we asked for meanwhile."""
        journal, orders = self.desk.journal, self.desk.state.orders
        before = [f for f in journal.fills.values() if f.symbol == symbol]
        until = until or max((f.seq for f in before), default=0) + 1
        held, since, prices = ZERO, 0, set[Decimal]()
        for old in sorted(before, key=lambda f: f.seq):
            if old.seq >= until:
                break
            now = held + old.quantity
            if held * now <= 0:  # it begins here, is over, or has turned
                since, prices = old.seq, set()
            held, order = now, orders.get(old.order)
            if order is not None and order.stop is not None:
                prices.add(order.stop)
        for price, last in self.link.asked.get(symbol, []):
            if since <= last < until:
                prices.add(Decimal(price))
        return held, prices

    async def _rates(self) -> None:
        """Settlements of holdings that cancel out, which the exchange never lists (L25-1).

        Each one stays owed until the exchange has said what it was or that there was none. A
        failed question says neither, and no contract waits for another one.
        """
        link = self.link
        for hour in range(link.rated + 1, feeds.hour_of(link.known) + 1):
            self._level(hour)
            link.rated = hour
        for symbol, first in list(link.again.items()):
            for hour in range(first, link.rated + 1):
                self._level(hour, symbol)
            del link.again[symbol]
        await asyncio.gather(*(self._owed(name) for name in list(link.owed)))

    def _level(self, hour: int, only: str = "") -> None:
        """Note what the strategies held against each other at this hour, by all known fills."""
        at = live.hour_ms(hour)
        books = self.desk.journal.books(until=at)
        held = books.symbols()
        for symbol in [only] if only else held:
            name = f"{symbol}@{at}"
            if symbol not in held or books.position(symbol):
                self.link.owed.pop(name, None)  # the account itself has it, or there was nothing
                self.desk.unsettle(name)
            elif name not in self.desk.journal.fundings:
                self.link.owed.setdefault(name, False)

    async def _owed(self, name: str) -> None:
        """Once a settlement is known to have been due, only its published value ends it."""
        symbol, _, moment = name.partition("@")
        link, at, now = self.link, int(moment), self.exchange.now()
        found, none = None, False
        try:
            found = await self.exchange.rate(symbol, at)
            if found is None:
                self._plan(symbol, await self.exchange.schedule(symbol))
                none = self._passed_by(symbol, at) or now - at >= SETTLED
        except bybit.Unclear as problem:
            print("no clear answer:", problem, file=sys.stderr)
        link.owed[name] = link.owed[name] or at in link.due.get(symbol, [])
        if found is not None:
            paid = ledger.Funding(name, at, symbol, *found, None)
            self._book(name, partial(self.desk.settle, paid))
        if found is not None or (none and not link.owed[name]):
            del link.owed[name]
        elif now - at >= SETTLED:
            text = f"the settlement {name} is still not known; new risk waits for it"
            self.tell(desk_warning(self.desk, name, text, now))

    def _plan(self, symbol: str, seen: bybit.Schedule | None) -> None:
        """Remember from when to when the same plan was seen, and every settlement it named.

        The named ones are kept for as long as a late execution can still show that the
        strategies cancelled out there, however often the plan changes meanwhile.
        """
        if seen is None:
            return
        link, (at, coming, every) = self.link, seen
        named = {*link.due.get(symbol, []), coming}
        if coming - every <= at:
            named.add(coming - every)
        first = self.exchange.now() - 7 * live.DAY  # older executions cannot be read (RECENT)
        link.due[symbol] = sorted(t for t in named if t >= first)
        plans = link.plans.setdefault(symbol, [])
        if plans and plans[-1][2:] == [coming, every]:
            plans[-1][1] = max(plans[-1][1], at)
        else:
            plans.append([at, at, coming, every])
            del plans[:-PLANS]

    def _passed_by(self, symbol: str, at: int) -> bool:
        """The same plan was seen before and after this moment, and it had none in between."""
        return any(
            coming - every <= first < at < last and at < coming
            for first, last, coming, every in self.link.plans.get(symbol, [])
        )

    def _settled(self) -> bool:
        """Nothing is owed between the books, up to this hour."""
        books, link = self.desk.books, self.link
        level = all(books.position(s) for s in books.symbols())
        return not (link.owed or link.again) and (
            level or link.rated >= feeds.hour_of(self.exchange.now())
        )

    async def _facts(self, look: bybit.Look | None, signal: Signal) -> live.Facts:
        exchange, desk = self.exchange, self.desk
        symbols = set(desk.books.symbols())
        if look is not None:
            symbols |= set(look.holdings.positions)
        if isinstance(signal, targets.Targets):
            symbols |= set(signal.strength) | set(signal.confidence)
        listed = sorted(s for s in symbols if s in exchange.listed)
        contracts = {s: c for s in listed if (c := await self._contract(s)) is not None}
        quotes = await asyncio.gather(*(exchange.quote(s) for s in listed))
        for symbol, seen in exchange.schedules.items():
            self._plan(symbol, seen)
        exchange.schedules.clear()
        held = look.holdings if look else bybit.Holdings({}, ZERO, ZERO, None, False)
        return live.Facts(
            quotes={s: q for s, q in zip(listed, quotes, strict=True) if q is not None},
            contracts=contracts,
            positions=held.positions,
            stops=look.stops if look else (),
            wallet=held.wallet,
            unrealised=held.unrealised,
            deposits=sum(map(Decimal, self.link.moved.values()), ZERO),
            complete=self.link.known,
            available=held.available,
            identified=exchange.proven,
            stream=self.watcher.up,
            clock=exchange.in_time,
            modes=held.one_way and look is not None and look.isolated,
            answered=look is not None,
            unsure=frozenset(self.link.unsure),
            settled=self._settled(),
            heard=self._heard,
        )

    async def _contract(self, symbol: str) -> live.Contract | None:
        """Kept for a while. Old limits still serve protection, but nothing new is traded by them."""
        now, kept = self.exchange.now(), self.contracts.get(symbol)
        inside = (now - feeds.ORIGIN) % live.HOUR < live.WINDOW
        if kept is not None and now - kept[0] < (FRESH if inside else STALE):
            return kept[1]
        most = self.limits.exposure * max(self.config.capital, self.desk.books.wallet())
        try:
            found = await self.exchange.contract(symbol, most)
        except bybit.Unclear:
            return replace(kept[1], trading=False) if kept else None
        self.contracts[symbol] = now, found
        return found

    # sending

    def _save(self, granted: str = "") -> bool:
        try:
            self.store.save(self.desk.state, self.link, granted)
        except sqlite3.Error as problem:
            text = f"the file cannot be written: {type(problem).__name__}"
            self.tell(desk_warning(self.desk, "file", text, self.exchange.now()))
            return False
        return True

    async def _refusal(self, order: live.Send, quote: live.Quote | None) -> str:
        """The last questions to the exchange before an order leaves. Empty when it may go."""
        exchange, desk = self.exchange, self.desk
        strategic = self._strategic(order.id)
        who = await exchange.identify()
        self._doubt(who)
        if who != bybit.PROVEN and (strategic or not exchange.proven):
            return "the account could not be proven again"
        if not strategic:
            return ""  # reduce-only, and the account of this key is proven
        try:
            held, leverage = await exchange.holding(order.symbol)
        except bybit.Unclear:
            return "the position could not be read again"
        if held != desk.books.position(order.symbol):
            return "the position has changed"
        if self._risky(order) and leverage != self.limits.leverage:
            return "the leverage setting differs"
        return self._too_late(order, quote)

    def _risky(self, order: live.Send) -> bool:
        return self.desk.state.orders[order.id].kind != pieces.SAFE

    def _too_late(self, order: live.Send, quote: live.Quote | None) -> str:
        """What time alone can change. Asked again when the file is written, without any wait."""
        now = self.exchange.now()
        if not self._strategic(order.id):
            return ""
        if quote is None or now - quote.at > self.limits.quote_age:
            return "the price behind it is too old"
        if self._risky(order):
            if not (self.exchange.in_time and self.watcher.up):
                return "the clock or the stream has failed"
            if not 0 <= now - live.hour_ms(self.desk.hour) < live.WINDOW:
                return "the window is over"
        return ""

    async def _send(self, order: live.Send, quote: live.Quote | None) -> None:
        """Save first, send once. What did not leave was not filled; what is unclear stays so."""
        desk, kind = self.desk, self.desk.state.orders[order.id].kind
        why = await self._refusal(order, quote)
        if not why:
            self.link.sent[order.id] = self.exchange.now()
            saved = self._save()
            if saved:
                try:
                    self.store.note(order, kind, self.exchange.now(), quote)
                except sqlite3.Error:
                    saved = False
            if not saved and self._strategic(order.id):
                why = "the file cannot be written"  # only protection may go without it (D45)
            why = why or self._too_late(order, quote)
        if why:
            self.link.sent.pop(order.id, None)
            desk.finish(order.id, ZERO)
            self._save()
            self._answer(order.id, "not sent")
            self.alert(f"{order.id} was not sent: {why}", not self._strategic(order.id))
            return
        told = await self.exchange.send(order)
        if told == bybit.REFUSED:
            self.link.sent.pop(order.id, None)
            desk.finish(order.id, ZERO)
            self.alert(f"{order.id} was refused by the exchange")
        elif told == bybit.UNKNOWN:
            desk.lose(order.id)
            self.alert(f"{order.id} had no clear answer; it is looked up and not sent again")
        self._save()
        self._answer(order.id, told)

    def _answer(self, order: str, told: str) -> None:
        try:
            self.store.answer(order, told)
        except sqlite3.Error:
            pass  # the desk's own state has it

    async def _set_stop(self, change: live.SetStop, strict: bool = False) -> str:
        """The only way a stop is changed. Returns the answer; empty when nothing was sent.

        Protection goes out with an earlier proof of the account and without a file that can be
        written. `strict` is for a change that nobody needs: it is not sent unless everything is
        read anew, fits, and was saved first.
        """
        exchange, link, state = self.exchange, self.link, self.desk.state
        symbol, quote = change.symbol, None
        if strict:
            quote = await self._fitting(change)
            if quote is None:
                return ""
        who = await exchange.identify()
        self._doubt(who)
        if not exchange.proven or (strict and who != bybit.PROVEN):
            return ""
        before = (
            link.unsure.get(symbol),
            list(link.asked.get(symbol, [])),
            state.closest.get(symbol),
        )
        link.unsure[symbol] = exchange.now()
        fills = [f.seq for f in self.desk.journal.fills.values() if f.symbol == symbol]
        asked, basis = link.asked.setdefault(symbol, []), (str(change.price), max(fills))
        asked.append(basis)
        del asked[:-20]
        if strict:
            state.closest[symbol] = change.price  # as when the desk itself moves it closer
        saved = self._save()
        if quote is not None and not (saved and self._still(change, quote)):
            self._undo(symbol, before)
            self._save()
            return ""
        told = await exchange.set_stop(change)
        if told != bybit.UNKNOWN:
            del link.unsure[symbol]
        if told == bybit.REFUSED:
            asked.remove(basis)  # it never stood there
            if strict:
                self._undo(symbol, before)
        if told not in (bybit.SENT, bybit.SAME):
            self.alert(f"the stop of {symbol} at {change.price:f} is {told}")
        self._save()
        return told

    def _undo(self, symbol: str, before: tuple[int | None, list[Any], Decimal | None]) -> None:
        """As it was before a change that never left, or was refused."""
        unsure, self.link.asked[symbol], closest = before
        self.link.unsure.pop(symbol, None)
        self.desk.state.closest.pop(symbol, None)
        if unsure is not None:
            self.link.unsure[symbol] = unsure
        if closest is not None:
            self.desk.state.closest[symbol] = closest

    async def _fitting(self, change: live.SetStop) -> live.Quote | None:
        """The price behind a change that nobody needs, if the whole account agrees by now."""
        symbol, state = change.symbol, self.desk.state
        look = await self._look()
        why = self._unexplained(look)
        if look is None or why:
            return None
        if not (look.holdings.one_way and look.isolated) or not await self._orders(look):
            return None
        if self.foreign or state.watch or state.cleaning or state.clearing:
            return None
        position, needed = look.holdings.positions.get(symbol), state.needed.get(symbol)
        stops = [s for s in look.stops if s.symbol == symbol and s.active]
        if position is None or needed is None or len(stops) != 1 or stops[0].price != needed:
            return None
        if not pieces.covers(stops[0], position, needed):
            return None
        if pieces.tighter(position.quantity, change.price, needed) != change.price:
            return None
        try:
            held, leverage = await self.exchange.holding(symbol)
        except bybit.Unclear:
            return None
        if leverage != self.limits.leverage:
            return None
        quote = await self.exchange.quote(symbol)
        if quote is None or held != position.quantity or not self._still(change, quote):
            return None
        return quote

    def _still(self, change: live.SetStop, quote: live.Quote) -> bool:
        """The price is new enough and has not reached that stop."""
        fresh = self.exchange.now() - quote.at <= self.limits.quote_age
        net = self.desk.books.position(change.symbol)
        return fresh and not pieces.passed(net, change.price, quote.last)

    # what the user asked for meanwhile

    async def _wishes(self, look: bybit.Look | None) -> bool:
        """Carry out what was asked for. False: it could not be read or kept, so nothing new.

        A command counts once it is saved with its result. Until then only a pause holds.
        """
        try:
            wishes = self.store.wishes(self.link.wish)
        except sqlite3.Error as problem:
            text = f"the commands cannot be read: {type(problem).__name__}"
            self.tell(desk_warning(self.desk, "wishes", text, self.exchange.now()))
            return False
        for number, what in wishes:
            state, last = self.desk.state, self.link.wish
            word, _, name = what.partition(" ")
            paused, order, answer = state.paused, state.orders.get(name), "done"
            clearing = state.clearing, state.clean_reason, self.link.finish
            if word == "unpause" and self._closed():
                answer = f"refused: {self._closed()}"
            elif word in ("pause", "unpause"):
                state.paused = word == "pause"
            elif word == "finish":
                answer = self._finish(name, look)
            elif word == "test-alerts":
                pass  # only after it was saved
            elif word == "absent":
                answer = await self._absent(name, look)
            else:
                answer = "not understood"
            gone = word == "absent" and answer == "done"
            sent = self.link.sent.pop(name, None) if gone else None
            if sent is not None:
                self.link.absent[name] = sent  # an execution of it is still looked for
            self.link.wish = number
            if not self._save(answer):
                self.link.wish, state.paused = last, paused or state.paused
                state.clearing, state.clean_reason, self.link.finish = clearing
                if gone and order is not None:
                    order.final, order.lost = None, True
                    self.link.absent.pop(name, None)
                    self.link.sent |= {} if sent is None else {name: sent}
                return False
            self.alert(f"{what}: {answer}", False)
            if word == "test-alerts":
                self._examples()
        return True

    def _examples(self) -> None:
        """The texts of real events, through the same table and the same way, but marked."""
        name = pieces.order_id(bybit.ENV, "D", 0, 0, "TESTUSDT")
        for text, urgent in (
            (f"{name} was refused by the exchange", True),
            (DOWN, True),
            (AGAIN + DOWN, False),
        ):
            try:
                self.store.alert(self.exchange.now(), live.Alert(f"[시험] {text}", urgent), True)
            except sqlite3.Error:
                print("the alert could not be saved", file=sys.stderr)

    # giving the account back

    def _finish(self, given: str, look: bybit.Look | None) -> str:
        """Accept the wish to sell everything. That is not the end of it; `_give_back` is."""
        if given != approval(self.config, self.store.purpose, self.desk.state, self.link):
            return "refused: this confirmation was made for something else"
        if self.link.finish:
            return "was already accepted and goes on"
        why = self._unready(look)
        if why:
            return f"refused: {why}"
        self.desk.clear("finish")
        self.link.finish = self.exchange.now()
        return "accepted"

    def _unready(self, look: bybit.Look | None) -> str:
        """What has to be explained before the account can be emptied, or called empty."""
        return self._unexplained(look) if self.desk.state.paused else "new risk is not paused"

    def _unexplained(self, look: bybit.Look | None) -> str:
        """What differs between this look and the books, or is still open."""
        desk, state = self.desk, self.desk.state
        trouble: list[str] | None = getattr(desk, "trouble", None)
        if look is None or trouble is None:
            return "the account was not compared yet; ask again"
        now, positions = look.holdings, look.holdings.positions
        moved = sum(map(Decimal, self.link.moved.values()), ZERO)
        held = {s: p.quantity for s, p in positions.items()}
        reasons = {
            "an order is not over": desk.pending(),
            "a stop change had no answer": self.link.unsure,
            "a settlement is not known": not self._settled(),
            "an account event is open": any(e.closed is None for e in desk.journal.events.values()),
            "the books do not match": trouble or state.strange or held != desk.books.net,
        }
        why = next((name for name, true in reasons.items() if true), "")
        # `trouble` was found by the look before; this one may be the first with another wallet.
        return why or next(iter(desk.money(positions, now.wallet, moved, now.unrealised)), "")

    async def _give_back(self, look: bybit.Look | None) -> None:
        """Done only when two looks, further apart than the lists may trail, show nothing at all."""
        link, state = self.link, self.desk.state
        if not link.finish or link.emptied:
            return
        busy = state.clearing or state.cleaning or self.desk.books.symbols()
        if busy or look is None or self._unready(look) or not await self.nothing(look):
            self.empty = 0
            return
        self.empty = self.empty or look.at
        if look.at - self.empty > 2 * LAG:
            self.end("the account is empty: no positions, orders or stops; it can be given back")

    async def nothing(self, look: bybit.Look) -> bool:
        """The exchange shows neither a position nor an order of any kind."""
        try:
            orders = await self.exchange.count_orders()
        except bybit.Unclear:
            return False
        return not (look.holdings.positions or look.stops or orders)

    def end(self, text: str) -> None:
        """Nothing is ever sent from this file again."""
        self.link.emptied = self.exchange.now()
        if self._save():
            self.alert(text, False)
        else:
            self.link.emptied = 0

    async def _absent(self, name: str, look: bybit.Look | None) -> str:
        """D54: only the user, who has looked it up, can say that an order never existed.

        Not against what the exchange shows: neither the order nor any execution of it. What
        appears only later opens the order again.
        """
        order = self.desk.state.orders.get(name)
        if order is None or not order.lost:
            return "this order is not unexplained"
        if look is None:
            return "the exchange did not answer; ask again"
        _, since = self._since()
        try:
            shown, _ = await self.exchange.ended(order)
            now = self.exchange.now()
            fills, _ = await self.exchange.fills(max(since, now - bybit.RECENT), now)
        except bybit.Unclear:
            return "the exchange did not answer; ask again"
        if shown:
            return "the exchange does show this order"
        if self.desk.journal.filled(name) or any(f.order == name for f in fills):
            return "the exchange shows an execution of this order"
        if self.desk.state.strange:
            return "an execution is still unexplained"
        self.desk.finish(name, ZERO)
        return "done"


def approval(config: Config, purpose: str, state: live.State, link: Link) -> str:
    """What the user repeats to give back this account of this campaign, and no other."""
    about = [bybit.ENV, config.account, purpose, state.campaign, state.start, state.first]
    return hashlib.sha256(json.dumps([*about, link.begun]).encode()).hexdigest()[:12]


def kept_id(actions: list[live.Action], order: live.Order) -> bool:
    return any(isinstance(a, live.Send) and a.id == order.id for a in actions)


def desk_warning(desk: live.Desk, key: str, text: str, now: int) -> list[live.Alert]:
    """The same warning at most once a minute, also after a restart."""
    last = desk.state.warned.get(key)
    if last is not None and now - last < live.REPEAT:
        return []
    desk.state.warned[key] = now
    return [live.Alert(text, True)]


# --- the program ----------------------------------------------------------------------------


class Clock:
    def now(self) -> datetime:
        return datetime.now(UTC)


async def begin(config: Config, store: Store, exchange: bybit.Exchange) -> live.State:
    """Take over an empty account (L3). Its first decision is the next Monday 00:00 (K7)."""
    if store.load() is not None:
        raise SystemExit("this account was already taken over")
    await exchange.check_clock()
    if await exchange.identify() != bybit.PROVEN:
        raise SystemExit("the key does not belong to this account, or it may do more than trade")
    now = exchange.now()
    paper = targets.read_record(config.inputs, feeds.hour_of(now))
    if paper.mode != "registered" or not paper.campaign:
        raise SystemExit("this is not the registered record")
    look = await exchange.look(now)
    if look.holdings.positions or await exchange.count_orders():
        raise SystemExit("the account still has positions or orders")
    if not (look.holdings.one_way and look.isolated):
        raise SystemExit("the account has to be one-way with isolated margin")
    first = max((feeds.hour_of(now) // targets.WEEK + 1) * targets.WEEK, paper.start)
    wallet = look.holdings.wallet
    state = live.State.begin(
        config.capital, config.rounding, paper.campaign, paper.start, first, wallet
    )
    store.save(state, Link(look.at, look.at, feeds.hour_of(look.at)))
    return state


def activate(config: Config, store: Store, confirm: str) -> str:
    """The user's own command. A start of the program never does this."""
    kept = store.load()
    if kept is None:
        raise SystemExit("this account was not taken over yet; use begin")
    mark = config.fingerprint()
    if confirm != mark[:12]:
        shown = json.dumps(asdict(config), indent=1, default=str)
        raise SystemExit(f"{shown}\nto allow new risk with these values: --confirm {mark[:12]}")
    state, link = kept
    state.activation = mark
    store.save(state, link)
    return mark


async def pass_on(
    store: Store,
    bot: Bot,
    chat: int,
    now: Callable[[], int],
    sleep: Callable[[float], Awaitable[None]],
) -> None:
    """Alerts go out in order. A failure is tried again and never touches the desk."""
    while True:
        row = store.untold()
        if row is None:
            await sleep(2)
            continue
        number, urgent, text = row
        body = f"[D121 데모] {'긴급: ' if urgent else ''}{text}"
        try:
            await bot.call("sendMessage", {"chat_id": chat, "text": body[:4000]})
        except BotError as problem:
            await sleep(max(problem.retry_after, 10))
            continue
        store.told(number, now())


async def watch(runner: Runner) -> None:
    """Look again at once when the stream says so, soon while something is open, else calmly.

    It ends only when the account was given back.
    """
    wake = runner.watcher.wake
    while True:
        wake.clear()
        try:
            soon = await runner.tick()
        except Exception as problem:  # protection must not end with one bad answer
            runner.alert(f"a look failed: {guard.where(problem)}")
            soon = True
        if runner.link.emptied:
            return
        try:
            await asyncio.wait_for(wake.wait(), QUICK if soon else CALM)
        except TimeoutError:
            pass


def connect(account: str, transport: Transport) -> bybit.Exchange:
    """The only place that reads the key, and only the demo entry of this desk."""
    store = KeyStore(windows_backend())
    credential = store.api(bybit.KEY, datetime.now(UTC))
    client = RestClient(bybit.settings(), credential, Clock(), transport, asyncio.sleep)
    return bybit.Exchange(client, account, bybit.registered(record.CONTRACTS))


async def serve(config: Config, store: Store) -> None:
    async with aiohttp.ClientSession() as session:
        exchange = connect(config.account, AiohttpTransport(session))
        await exchange.check_clock()
        watcher = Watcher(exchange.rest)
        kept = store.load()
        first = kept[0].first if kept else 0

        def signal(now: int) -> Signal:
            return targets.signal(config.status, config.inputs, first, now)

        runner = Runner(config, store, exchange, watcher, signal, guard.others)
        await drive(runner, session, AiohttpSockets(session))


def listen(watcher: Watcher, sockets: SocketFactory) -> Coroutine[Any, Any, None]:
    """The private stream. What it says about itself is never written anywhere."""
    streams = StreamRunner(bybit.settings(), Clock(), sockets, asyncio.sleep, lambda _: None)
    return streams.private(cast(BybitGateway, watcher), watcher.synchronize)


async def drive(runner: Runner, session: aiohttp.ClientSession, sockets: SocketFactory) -> None:
    """The stream, the alerts and the desk beside each other, until the account is given back."""
    store, chat = runner.store, runner.config.telegram_chat
    async with asyncio.TaskGroup() as group:
        beside = [group.create_task(listen(runner.watcher, sockets))]
        if chat is not None:
            bot = BotClient(session, KeyStore(windows_backend()).get(TOKEN), 10)
            words = pass_on(store, bot, chat, runner.exchange.now, asyncio.sleep)
            beside.append(group.create_task(words))
        await watch(runner)
        for _ in range(60):  # the last alerts still go out
            if chat is None or store.untold() is None:
                break
            await asyncio.sleep(1)
        for task in beside:
            task.cancel()


def main(words: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    p.add_argument("command", choices=["begin", "activate", "run", *WISHES])
    p.add_argument("order", nargs="?", default="", help="for absent: the order's number")
    p.add_argument("--config", type=Path, required=True)
    p.add_argument("--confirm", default="", help="for activate, absent and finish")
    a = p.parse_args(words)
    config = read_config(a.config)
    config.data.mkdir(parents=True, exist_ok=True)
    path = config.data / "d121-live-demo.sqlite"
    if a.command in WISHES:
        leave(config, Store(path, config.account), a.command, a.order, a.confirm)
        return
    if a.command == "activate":
        with alone(config.data):
            mark = activate(config, Store(path, config.account), a.confirm)
        print("new risk is allowed for", mark[:12])
        return
    with guard.only(), alone(config.data), guard.quiet():
        undisturbed()
        store = Store(path, config.account)
        if a.command == "begin":
            print("first decision", feeds.stamp(asyncio.run(take_over(config, store)).first))
        else:
            asyncio.run(serve(config, store))


def leave(config: Config, store: Store, command: str, order: str, confirm: str) -> None:
    """Leave a wish. Whether it can be granted is decided by the running program."""
    if command == "absent" and (not order or confirm != order):
        raise SystemExit("look the order up at the exchange, then repeat it: --confirm ORDER")
    if command == "finish":
        kept = store.load()
        if kept is None:
            raise SystemExit("this account was not taken over yet")
        state, link = kept
        order = approval(config, store.purpose, state, link)
        if confirm != order:
            sides = state.journal.books().side.items()
            held = {n: {s: str(q) for s, q in b.quantity.items()} for n, b in sides}
            raise SystemExit(
                f"campaign {state.campaign}, held by the strategies: {json.dumps(held)}\n"
                f"to sell all of it and give the account back: --confirm {order}"
            )
    store.wish(f"{command} {order}".strip(), int(datetime.now(UTC).timestamp() * 1000))
    print("left for the running program")


def undisturbed() -> None:
    """Asked at every start, so also after a restart of the PC."""
    why = guard.others() or guard.programs()
    if why:
        raise SystemExit(f"the demo account is not handed over: {why}")


async def take_over(config: Config, store: Store) -> live.State:
    async with aiohttp.ClientSession() as session:
        exchange = connect(config.account, AiohttpTransport(session))
        return await begin(config, store, exchange)


if __name__ == "__main__":
    main()
