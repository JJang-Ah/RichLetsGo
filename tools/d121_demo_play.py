"""Step 2 of the demo check: fixed small goals through the real runner (M2-22e, PR 3).

docs/tasks/M2-22e-pr3.md sections 3.2, 5 and 6 say what happens here. Only the start, the number
of the week, the campaign's name and the goals are made up; the clock, the order numbers, the
window, the sizing, the stops, the limits and the books are those of d121_live_run. The numbers
below are for this check only and are no proposal for operating values.
"""

import asyncio
import copy
import hashlib
import json
import sqlite3
import sys
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime
from decimal import ROUND_DOWN, Decimal
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import d121_feed as feeds
import d121_live as live
import d121_live_books as ledger
import d121_live_bybit as bybit
import d121_live_guard as guard
import d121_live_orders as pieces
import d121_live_run as run
import d121_live_targets as targets
import d121_rules as rules
import d121_small as small

from richletsgo.exchange.bybit.rest import RestClient, Transport
from richletsgo.exchange.bybit.streams import Socket, SocketFactory

ZERO = Decimal(0)
CREATE, STOP = "/v5/order/create", "/v5/position/trading-stop"
CAPITAL, LEVERAGE = Decimal(250), Decimal(2)
DISTANCE = {1: "0.2", 2: "0.005"}
ONE = Decimal(35)  # USDT that new risk may bring one contract to; the two together stay below
BOTH = 2 * ONE
SMALL = Decimal(5)  # USDT, below the smallest order for new risk
READY = 5 * 60_000  # everything is prepared this long before the first hour
PROTECTED = 10_000  # a fill has its proven stop within this time
NAKED = 30_000
PATIENCE = 24  # hours for one step
SPAN = 26  # hours that bundle 2 needs before the locks can end
CUT = 80_000  # the stream is kept away for this long
AGAIN = 60_000  # a killed program is back within this time
LATE = 10 * 60_000  # the registered record writes its status every minute
NOISY = 60_000  # answers with moving prices are kept once a minute
MOVING = frozenset(
    "/v5/" + p for p in ("market/time", "market/tickers", "position/list", "account/wallet-balance")
)
CLOSER = 3  # ticks that the stop has to move in T2
UNEXPECTED = "an execution that was not expected"
ORDINARY = (None, "", "UNKNOWN")  # what an order that is no stop says about its kind
BY_HAND = ("CreateByClosing", "CreateByUser")  # neither a liquidation, ADL nor a stop


# --- what is asked, kept and withheld -------------------------------------------------------


class Forbidden(RuntimeError):
    """This program must not send such a request."""


class Keep:
    """The transport. It keeps harmless answers, and can withhold one receipt (T6)."""

    def __init__(self, inner: Transport, folder: Path, now: Callable[[], int], post: bool) -> None:
        self.inner, self.path, self.now, self.post = inner, folder / "answers.jsonl", now, post
        self.last: dict[str, tuple[str, int]] = {}
        self.posts = self._read_posts()  # when, path, contract, order number
        self.withhold = False  # the next receipt of an order
        self.leaked = ""
        self.slowest: dict[str, int] = {}

    async def request(
        self, method: str, url: str, headers: Mapping[str, str], body: str | None, timeout: float
    ) -> tuple[int, bytes]:
        where = urlsplit(url)
        asked = json.loads(body) if body else dict(parse_qsl(where.query))
        if method != "GET":
            if not self.post:
                raise Forbidden("this step only looks")
            order = str(asked.get("orderLinkId", ""))
            post = self.now(), where.path, str(asked.get("symbol", "")), order
            self.write({"post": post})  # first, so that a restart knows that it may have left
            self.posts.append(post)
        begun = self.now()
        status, raw = await self.inner.request(method, url, headers, body, timeout)
        self.slowest[where.path] = max(self.slowest.get(where.path, 0), self.now() - begun)
        self.keep(where.path, asked, status, raw)
        if self.withhold and where.path == CREATE:
            self.withhold = False
            self.write({"at": self.now(), "path": CREATE, "withheld": "by this program"})
            raise ConnectionError("withheld")
        return status, raw

    def _read_posts(self) -> list[tuple[int, str, str, str]]:
        if not self.path.exists():
            return []
        out = []
        for line in self.path.read_text("utf-8").splitlines():
            if line.startswith('{"post"') and line.endswith("}"):
                at, path, symbol, order = json.loads(line)["post"]
                out.append((at, path, symbol, order))
        return out

    def keep(self, path: str, asked: Mapping[str, Any], status: int, raw: bytes) -> None:
        now, row = self.now(), {"path": path}
        if path not in guard.KEPT:
            return
        try:
            reply = json.loads(raw)
            code, result = reply["retCode"], reply["result"]
        except (KeyError, TypeError, ValueError):
            self.write({"at": now, **row, "http": status, "problem": "not a Bybit answer"})
            return
        if status != 200 or code != 0:
            self.write({"at": now, **row, "http": status, "retCode": code})
            return
        if not guard.harmless(result):
            self.leaked = path
            return
        name = " ".join([path, *(str(asked.get(k, "")) for k in ("symbol", "orderFilter"))])
        digest = hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()
        before = self.last.get(name)
        if before and (digest == before[0] or (path in MOVING and now - before[1] < NOISY)):
            return
        self.last[name] = digest, now
        self.write({"at": now, **row, "time": reply.get("time"), "result": result})

    def heard(self, message: Mapping[str, Any]) -> None:
        """An order, execution, position or wallet that the private stream reported."""
        if not guard.harmless(dict(message)):
            self.leaked = "the private stream"
        elif message.get("topic") in ("order", "execution", "position", "wallet"):
            topic = message["topic"]
            self.write({"at": self.now(), "stream": topic, "data": message.get("data")})

    def write(self, row: Mapping[str, Any]) -> None:
        with self.path.open("a", encoding="utf-8") as file:
            file.write(json.dumps(row, ensure_ascii=False) + "\n")


class Ears(run.Watcher):
    def __init__(self, rest: RestClient, keep: Keep) -> None:
        super().__init__(rest)
        self.keep = keep

    async def on_private_message(self, message: dict[str, Any]) -> None:
        self.keep.heard(message)
        await super().on_private_message(message)


class Cuttable:
    """The stream's connections, which this program can cut for a while (R7, T7)."""

    def __init__(self, inner: SocketFactory, now: Callable[[], int]) -> None:
        self.inner, self.now, self.until = inner, now, 0
        self.gone = asyncio.Event()

    def cut(self, length: int) -> None:
        self.until = self.now() + length
        self.gone.set()

    def connect(self, url: str) -> AbstractAsyncContextManager[Socket]:
        return self._connect(url)

    @asynccontextmanager
    async def _connect(self, url: str) -> AsyncIterator[Socket]:
        if self.now() < self.until:
            raise ConnectionError("cut by this program")
        self.gone.clear()
        async with self.inner.connect(url) as socket:
            yield _Socket(socket, self.gone)


class _Socket:
    def __init__(self, inner: Socket, gone: asyncio.Event) -> None:
        self.inner, self.gone = inner, gone

    async def send(self, data: dict[str, Any]) -> None:
        await self.inner.send(data)

    async def receive(self) -> dict[str, Any]:
        got, gone = (
            asyncio.ensure_future(self.inner.receive()),
            asyncio.ensure_future(self.gone.wait()),
        )
        try:
            await asyncio.wait({got, gone}, return_when=asyncio.FIRST_COMPLETED)
            if self.gone.is_set():
                raise ConnectionError("cut by this program")
            return got.result()
        finally:
            for task in (got, gone):
                task.cancel()


# --- the steps ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Step:
    """The whole goal of an hour in USDT. `None`: exactly against what R holds."""

    name: str
    r: tuple[int, int]
    d: tuple[int | None, int]


STEPS = {
    1: (
        Step("T1", (20, 0), (0, 10)),
        Step("T2", (20, 0), (0, 25)),
        Step("T3", (20, 0), (0, 25)),
        Step("T4", (20, 0), (0, 4)),
        Step("T5", (20, 0), (0, 0)),
        Step("T6", (20, 0), (8, 10)),
        Step("T7", (20, 0), (0, 10)),
        Step("T8a", (20, 0), (None, 10)),
        Step("T8b", (20, 0), (0, 10)),
        Step("T9", (20, 0), (0, 10)),
    ),
    2: (Step("T10/T11", (15, 15), (15, -8)),),
}

Cells = dict[str, dict[str, str]]  # strategy -> contract -> signed quantity


@dataclass
class Plan:
    """Fixed once and read again after every restart; nothing in it is calculated anew."""

    bundle: int
    h0: int
    a: str
    b: str
    step: int = 0
    began: int = 0  # hour in which this step's goals came into force
    goals: Cells = field(default_factory=dict)
    done: list[dict[str, Any]] = field(default_factory=list)  # step, hour, what was seen
    marks: dict[str, Any] = field(default_factory=dict)  # what is seen of the present step
    facts: dict[str, Any] = field(default_factory=dict)  # measured along the way
    over: str = ""

    @property
    def now(self) -> Step:
        return STEPS[self.bundle][self.step]

    @property
    def passed(self) -> bool:
        return bool(self.done) and self.done[-1]["step"] == self.now.name


def next_monday(hour: int) -> int:
    """The first Monday 00:00 UTC after an hour. Locks of its week end one hour later."""
    return (hour // targets.WEEK + 1) * targets.WEEK


def first_hour(now: int, bundle: int) -> int:
    """The next full hour that leaves time to prepare, and for bundle 2 also to finish."""
    hour = feeds.hour_of(now + READY - 1) + 1
    if bundle == 2 and not may_begin(hour):
        later = next_monday(hour) + 1 if hour % targets.WEEK else hour + 1
        raise SystemExit(f"bundle 2 cannot begin now; the next possible hour: {feeds.stamp(later)}")
    return hour


def may_begin(hour: int) -> bool:
    """L20-4 frees a stopped contract on Monday 01:00 whatever number of the week is injected."""
    return bool(hour % targets.WEEK) and hour + SPAN <= next_monday(hour)


def limits(bundle: int) -> live.Limits:
    return live.Limits(
        exposure=Decimal("0.5"), leverage=LEVERAGE, distance=Decimal(DISTANCE[bundle]),
        buffer=Decimal("0.3"), daily=Decimal("0.05"), daily_basis="initial",
        fall=Decimal("0.2"), on_fall="keep", outage=None, shares=None, rest=None,
        fee=Decimal("0.001"), quote_age=5_000, tolerance=Decimal("0.01"),
    )  # fmt: skip


def config(account: str, chat: int | None, status: Path, folder: Path, bundle: int) -> run.Config:
    """The version of the check is a part of the decision, so a changed one locks new risk."""
    files = sorted(Path(__file__).parent.glob("d121_demo_*.py"))
    text = b"".join(p.read_bytes().replace(b"\r\n", b"\n") for p in files)
    decision = f"check-{bundle}-{hashlib.sha256(text).hexdigest()[:12]}"
    return run.Config(
        account, CAPITAL, Decimal("0.0001"), decision, limits(bundle), chat, status, status, folder
    )


# --- the contracts --------------------------------------------------------------------------


def unfit(contract: live.Contract, price: Decimal, every: int | None) -> str:
    """Why a contract cannot show every step of the check. Nothing is rounded up to make it fit."""
    spec = contract.spec
    reasons = {
        "not trading, or about to end": not contract.trading or contract.ends is not None,
        "settled less often than every eight hours": every is None or every > 8 * live.HOUR,
        "one step of the quantity": not Decimal("0.2") <= spec.step * price <= 2,
        "the smallest quantity": spec.minimum * price > 4,
        "the smallest order": spec.notional > SMALL,
        "one step of the price": contract.tick > price * Decimal("0.0005"),
    }
    return next((name for name, true in reasons.items() if true), "")


def units(value: Decimal, price: Decimal, spec: small.Spec) -> Decimal:
    size = (abs(value) / price / spec.step).to_integral_value(ROUND_DOWN) * spec.step
    return size.copy_sign(value)


# --- the table in the desk's own file -------------------------------------------------------


def load_plan(store: run.Store) -> Plan | None:
    store.db.execute("create table if not exists play(id int primary key, body text)")
    row = store.db.execute("select body from play").fetchone()
    return None if row is None else Plan(**json.loads(row[0]))


def save_plan(store: run.Store, plan: Plan) -> None:
    with store.db:
        body = json.dumps(asdict(plan))
        store.db.execute("insert or replace into play values(0, ?)", (body,))


async def prepare(
    config: run.Config, store: run.Store, exchange: bybit.Exchange, bundle: int, a: str, b: str
) -> Plan:
    """What `begin` does for the real desk, for a check that starts at the next full hour."""
    load_plan(store)  # makes its table
    if store.load() is not None:
        raise SystemExit("this bundle was already begun")
    await exchange.check_clock()
    if not exchange.in_time:
        raise SystemExit("the clock cannot be compared with the exchange's")
    if await exchange.identify() != bybit.PROVEN:
        raise SystemExit("the key does not belong to this account, or it may do more than trade")
    look = await exchange.look(exchange.now())
    if look.holdings.positions or await exchange.count_orders():
        raise SystemExit("the account still has positions or orders")
    if not (look.holdings.one_way and look.isolated):
        raise SystemExit("the account has to be one-way with isolated margin")
    if a == b:
        raise SystemExit("two different contracts are needed")
    for symbol in (a, b):
        contract, quote = await exchange.contract(symbol, BOTH), await exchange.quote(symbol)
        plan_seen = exchange.schedules.get(symbol)
        why = (
            "no price"
            if quote is None
            else unfit(contract, quote.last, plan_seen[2] if plan_seen else None)
        )
        if why:
            raise SystemExit(f"{symbol} does not fit this check: {why}")
        if contract.leverage != (LEVERAGE, LEVERAGE):
            raise SystemExit(f"set the leverage of {symbol} to {LEVERAGE} first")
    now = exchange.now()
    h0 = first_hour(now, bundle)
    plan = Plan(bundle, h0, a, b, began=h0)
    save_plan(store, plan)
    state = live.State.begin(
        config.capital, config.rounding, f"check-{bundle}-{h0}", h0 - 1, h0 - 1,
        look.holdings.wallet,
    )  # fmt: skip
    store.save(state, run.Link(look.at, look.at, feeds.hour_of(look.at)))
    run.activate(config, store, config.fingerprint()[:12])
    return plan


# --- the runner with fixed goals ------------------------------------------------------------


class Player(run.Runner):
    """The real runner. It gets its goals here, and says after every look what it has shown."""

    def __init__(
        self,
        config: run.Config,
        store: run.Store,
        exchange: bybit.Exchange,
        watcher: run.Watcher,
        keep: Keep,
        cut: Callable[[int], None],
    ) -> None:
        plan = load_plan(store)
        if plan is None:
            raise SystemExit("this bundle was not begun")
        super().__init__(config, store, exchange, watcher, self.goal, guard.others)
        if self.desk.state.activation != config.fingerprint():
            raise SystemExit("the program or its values have changed; finish this bundle first")
        self.plan, self.keep, self.cut = plan, keep, cut
        self.quotes: dict[str, live.Quote] = {}
        self.seen: bybit.Look | None = None
        self.saved = ""
        if plan.over:  # nothing that was asked for in between opens it again
            self.desk.state.paused = True

    @property
    def pair(self) -> tuple[str, str]:
        return self.plan.a, self.plan.b

    # goals

    def goal(self, now: int) -> run.Signal:
        plan, hour = self.plan, feeds.hour_of(now)
        if hour < plan.h0:
            return targets.Missing("the check has not begun", waiting=True)
        if not (set(self.pair) <= set(self.quotes) & set(self.contracts) and plan.goals):
            return targets.Missing("the check has no price yet", waiting=True)
        marks = {s: q.mark for s, q in self.quotes.items()}
        weights: dict[str, dict[str, float]] = {}
        for side, cells in plan.goals.items():
            equity = self.desk.books.side[side].equity(marks)
            weights[side] = {}
            for symbol, text in cells.items():
                size, spec = Decimal(text), self.contracts[symbol][1].spec
                # Half a step more, so that rounding down gives exactly this quantity.
                value = (abs(size) + spec.step / 2) * self.quotes[symbol].last / equity
                weights[side][symbol] = float(value.copy_sign(size)) if size else 0.0
        campaign = self.desk.state.campaign
        return targets.Targets(hour, plan.h0 - 1, weights["R"], weights["D"], campaign)

    def cells(self, step: Step) -> Cells:
        """Quantities by the prices of this moment. A cell that asks for the same stays as it is."""
        plan, out = self.plan, {"R": dict[str, str](), "D": dict[str, str]()}
        last = STEPS[plan.bundle][plan.step] if plan.goals else None
        for side in ledger.STRATEGIES:
            for i, symbol in enumerate(self.pair):
                value = (step.r if side == "R" else step.d)[i]
                if last is not None and value == (last.r if side == "R" else last.d)[i]:
                    out[side][symbol] = plan.goals[side][symbol]
                elif value is None:
                    out[side][symbol] = str(-self.desk.books.held("R", symbol))
                else:
                    spec = self.contracts[symbol][1].spec
                    size = units(Decimal(value), self.quotes[symbol].last, spec)
                    out[side][symbol] = str(size)
        return out

    def impossible(self, goals: Cells) -> str:
        """Every piece on the way to these goals has to be one that the exchange can take."""
        for symbol in self.pair:
            spec, price = self.contracts[symbol][1].spec, self.quotes[symbol].last
            books = self.desk.books
            held = {s: books.held(s, symbol) for s in ledger.STRATEGIES}
            for side in ledger.STRATEGIES:
                change = Decimal(goals[side][symbol]) - held[side]
                for piece in pieces.split(held[side], sum(held.values(), ZERO), change):
                    kind = pieces.classify(held[side], sum(held.values(), ZERO), piece)
                    if abs(piece) < spec.minimum or abs(piece) % spec.step:
                        return f"{side} cannot trade {piece} {symbol}"
                    if kind != pieces.SAFE and abs(piece) * price < spec.notional:
                        return f"{side} {piece} {symbol} is below the smallest order"
                    held[side] += piece
        return ""

    # one look

    async def tick(self) -> bool:
        """The real look in the middle. Whatever fails around it never keeps protection waiting."""
        self.seen = None  # without a new look nothing is judged by an old one
        try:
            await self._prices()
            self._turn()
        except Exception as problem:
            self.halt(f"the check itself failed: {guard.where(problem)}")
        soon = await super().tick()
        try:
            self._watch_out()
            if not self.plan.over:
                await self._judge()
            self._keep_plan()
        except Exception as problem:
            self.halt(f"the check itself failed: {guard.where(problem)}")
        self._save()  # also a pause that was decided only now
        return soon

    def _before(self, look: bybit.Look | None) -> None:
        """What is known by now stops the check before anything new can be decided."""
        try:
            self._watch_out()
        except Exception as problem:
            self.halt(f"the check itself failed: {guard.where(problem)}")

    def _ours(self, row: bybit.Open) -> bool:
        """Also the closing that T9 has asked for, while it is being filled; it is proven later."""
        marks, stop = self.plan.marks, row.stop
        if self.plan.now.name == "T9" and row.kind == "Market" and stop.kind in ORDINARY:
            for i in range(len(marks.get("asked", []))):
                symbol, change = marks["expected"][i]
                if not row.name and (stop.symbol, stop.quantity) == (symbol, Decimal(change)):
                    return self._one_order(i, row.id)
        return super()._ours(row)

    def _one_order(self, index: int, name: str) -> bool:
        """A notice is for one order: the first one seen, open or filled, also after a restart."""
        ids = self.plan.marks["ids"]
        if len(ids) == index:
            ids.append(name)
            try:
                self._keep_plan()
            except sqlite3.Error:
                return False  # after a restart any other one could take its place
        return index < len(ids) and ids[index] == name

    def _closed(self) -> str:
        over = self.plan.over
        return super()._closed() or (f"this bundle is over ({over})" if over else "")

    async def _prices(self) -> None:
        found = await asyncio.gather(*(self.exchange.quote(s) for s in self.pair))
        self.quotes |= {s: q for s, q in zip(self.pair, found, strict=True) if q is not None}
        for symbol in self.pair:
            await self._contract(symbol)

    async def _look(self) -> bybit.Look | None:
        self.seen = await super()._look()
        return self.seen

    def _record(self, fill: ledger.Fill) -> None:
        super()._record(fill)
        delays = self.plan.facts.setdefault("listed", {})  # how late the exchange lists its trades
        delays.setdefault(fill.id, self.exchange.now() - fill.at)

    def _keep_plan(self) -> None:
        body = json.dumps(asdict(self.plan))
        if body != self.saved:
            save_plan(self.store, self.plan)
            self.saved = body

    def _turn(self) -> None:
        """At a full hour: the first goals, or the next ones once the step before has passed."""
        plan, now = self.plan, self.exchange.now()
        hour, desk = feeds.hour_of(now), self.desk
        if plan.bundle == 2 and hour >= next_monday(plan.h0):
            zero = {s: dict.fromkeys(self.pair, "0") for s in ledger.STRATEGIES}
            if plan.goals != zero:
                plan.goals = zero  # the locks are about to end, and nothing may come back
                self.miss("the week ended before everything was seen; all goals are zero now")
            return
        ready = set(self.pair) <= set(self.quotes) & set(self.contracts)
        inside = 0 <= now - live.hour_ms(hour) < live.WINDOW
        fresh = desk.started <= live.hour_ms(hour) and desk.state.planned != hour
        if plan.over or hour < plan.h0 or not (ready and inside and fresh):
            return
        if not plan.goals:
            if hour != plan.h0:
                return  # `_judge` says that the first hour was missed
            step = plan.now
        elif plan.passed and plan.step + 1 < len(STEPS[plan.bundle]):
            step = STEPS[plan.bundle][plan.step + 1]
            if not self._time_for(step, hour):
                return
        else:
            return
        goals = self.cells(step)
        why = self.impossible(goals)
        if not why and step.name == "T4":
            left = abs(Decimal(goals["D"][plan.b])) * self.quotes[plan.b].last
            why = "" if 0 < left < SMALL else f"{left} USDT would be left"
        if why:
            self.tell(run.desk_warning(desk, "step", f"{step.name} waits: {why}", now))
            return
        if plan.goals:
            plan.step += 1
        plan.goals, plan.began, plan.marks = goals, hour, {}
        if step.name == "T6":
            self.keep.withhold = True
            plan.marks["withheld"] = True
        self._keep_plan()

    def _time_for(self, step: Step, hour: int) -> bool:
        due = self.link.due.get(self.plan.a, [])
        if step.name == "T2":
            return self._stop_would_move(step)
        if step.name == "T8a":
            return live.hour_ms(hour + 1) in due
        if step.name == "T8b":
            return live.hour_ms(hour) in due
        return True

    def _stop_would_move(self, step: Step) -> bool:
        """T2 shows a stop that moves before the addition, which only a better price brings."""
        b, desk = self.plan.b, self.desk
        contract, price = self.contracts[b][1], self.quotes[b].last
        now, more = desk.state.needed.get(b), units(Decimal(step.d[1]), price, contract.spec)
        net = desk.books.position(b)
        if now is None or more <= net:
            return False
        entry = pieces.average_after(net, desk.books.average[b], more - net, price)
        stop = pieces.stop_price(net, entry, self.limits.distance, contract.tick)
        return stop - now >= CLOSER * contract.tick

    # what may never happen

    def halt(self, text: str) -> None:
        """Stop the check. Protection goes on, and new risk stays paused until the end."""
        if not self.plan.over.startswith("stopped"):
            self.plan.over = f"stopped: {text}"
            self._close()
            self.alert(f"the check is stopped: {text}")
        self.desk.state.paused = True

    def _close(self) -> None:
        """Kept at once: a program that ends right here must not go on later."""
        self.desk.state.paused = True
        try:
            self._keep_plan()
        except sqlite3.Error as problem:
            print("the check's end could not be kept:", type(problem).__name__, file=sys.stderr)
        self._save()

    def miss(self, text: str) -> None:
        """This bundle cannot show everything. What is held can be given back with `finish`."""
        if not self.plan.over:
            self.plan.over = f"incomplete: {text}"
            self._close()
            self.alert(f"{self.plan.now.name} is incomplete: {text}")

    def _doubt(self, who: str) -> None:
        super()._doubt(who)
        if who in (bybit.FOREIGN, bybit.VAGUE):
            self.halt("the account could not be proven")

    def _watch_out(self) -> None:
        plan, desk, now = self.plan, self.desk, self.exchange.now()
        kinds = {k for e in desk.journal.events.values() for k in e.orders.values()}
        closing = plan.now.name == "T9" and "expected" in plan.marks
        if self.intruder:
            self.halt(self.intruder)
        if self.foreign:
            self.halt("an open order that is not ours")
        if self.keep.leaked:
            self.halt(f"an answer of {self.keep.leaked} had a field that sounds secret")
        if ledger.EMERGENCY in kinds:
            self.halt("an emergency reduction was needed")
        if desk.state.strange and not closing:
            self.halt("an execution that is not ours")
        by_hand = plan.marks.get("closed", []) if closing else []  # proven, and only these
        since = [w.since for s, w in desk.state.watch.items() if s not in by_hand]
        if since and now - min(since) > NAKED:  # also while the account does not answer
            self.halt("a position was without a proven stop for more than 30 seconds")
        if plan.bundle == 1 and ledger.STOP in kinds:
            self.miss("a stop has fired")
        late = self._record_is_late(now)
        if late:
            self.halt(late)

    def _record_is_late(self, now: int) -> str:
        """The registered paper record comes first; it is only read."""
        facts = self.plan.facts
        try:
            shown = json.loads(self.config.status.read_text("utf-8"))
            facts["record"] = int(datetime.fromisoformat(shown["at"]).timestamp() * 1000)
        except (OSError, KeyError, TypeError, ValueError):
            facts.setdefault("record", now)  # it is written anew just now, or it is gone
        last = facts["record"]
        return "the registered record has fallen behind" if now - last > LATE else ""

    async def _refusal(self, order: live.Send, quote: live.Quote | None) -> str:
        why = self._beyond(order, quote)
        if why:
            self.halt(why)
            return why
        why = await super()._refusal(order, quote)
        new = self._strategic(order.id) and self._risky(order)  # protection is never held back
        if not why and new and (self.plan.over or self.keep.leaked):
            return "the check is over"  # known only since this order was decided
        return why

    def _beyond(self, order: live.Send, quote: live.Quote | None) -> str:
        """Nothing outside the two contracts, and new risk only up to the limits of this check."""
        if order.symbol not in self.pair:
            return f"{order.symbol} is not a contract of this check"
        prices = {s: q.last for s, q in self.quotes.items()}
        if quote is not None:
            prices[order.symbol] = quote.last
        nets = {s: self.desk.books.position(s) for s in self.pair}
        if abs(nets[order.symbol] + order.quantity) <= abs(nets[order.symbol]):
            return ""  # a reduction is never held back
        for one in self.desk.pending():  # as if everything without an answer were filled
            rest = one.quantity - self.desk.journal.filled(one.id)
            if abs(nets[one.symbol] + rest) > abs(nets[one.symbol]) or one.id == order.id:
                nets[one.symbol] += rest
        if max(abs(q) * prices[s] for s, q in nets.items()) > ONE:
            return f"{order.id} would go beyond the limits of this check"
        return ""

    async def _set_stop(self, change: live.SetStop, strict: bool = False) -> str:
        if change.symbol not in self.pair:
            self.halt(f"{change.symbol} is not a contract of this check")
            return ""
        return await super()._set_stop(change, strict)

    # what was shown

    def _calm(self) -> bool:
        """Every cell holds its goal, every position has one proven stop, nothing is open."""
        plan, desk = self.plan, self.desk
        if self.seen is None or desk.pending() or desk.state.watch or desk.trouble:
            return False
        if desk.state.strange or desk.state.cleaning or not self._settled():
            return False
        for side, cells in plan.goals.items():
            if any(desk.books.held(side, s) != Decimal(q) for s, q in cells.items()):
                return False
        counts = {s: len(self._stops_of(s)) for s in self.pair}
        return all(n == bool(desk.books.position(s)) for s, n in counts.items())

    def _stops_of(self, symbol: str) -> list[pieces.Stop]:
        return [s for s in self.desk.facts.stops if s.symbol == symbol and s.active]

    def _measure_protection(self) -> dict[str, int]:
        """ms from the last fill of a contract until its whole position had a proven stop."""
        times = self.plan.facts.setdefault("protected", {})
        for symbol in self.pair:
            fills = [f for f in self.desk.journal.fills.values() if f.symbol == symbol]
            if not fills or not self.desk.books.position(symbol):
                continue
            last = max(fills, key=lambda f: f.seq)
            if symbol not in self.desk.state.watch and last.id not in times:
                times[last.id] = self.exchange.now() - last.at
        ids = {s: [f for f in self.desk.journal.fills.values() if f.symbol == s] for s in self.pair}
        latest = {s: max(f, key=lambda x: x.seq).id for s, f in ids.items() if f}
        return {s: times[i] for s, i in latest.items() if i in times}

    def _pass(self, **seen: Any) -> None:
        plan = self.plan
        plan.done.append({"step": plan.now.name, "at": self.exchange.now(), "seen": seen})
        self.alert(f"{plan.now.name} passed", False)
        if plan.step + 1 == len(STEPS[plan.bundle]):
            plan.over = "passed"
            self.desk.state.paused = True

    async def _judge(self) -> None:
        plan, now = self.plan, self.exchange.now()
        hour = feeds.hour_of(now)
        if hour < plan.h0:
            return
        times = self._measure_protection()
        first = live.hour_ms(plan.h0) + live.WINDOW
        if now >= first and not self._r_is_there():
            self.miss("R could not be entered in the first hour")
        elif plan.passed:
            waited = hour - feeds.hour_of(plan.done[-1]["at"])
            if waited > PATIENCE:
                after = STEPS[plan.bundle][plan.step + 1].name
                self.miss(f"no hour suited {after} for {PATIENCE} hours")
        elif plan.goals:
            if plan.bundle == 1 and hour - plan.began > PATIENCE:
                self.miss(f"not everything was seen within {PATIENCE} hours")
                return
            name = plan.now.name.replace("/", "_").lower()
            result = getattr(self, f"_{name}")(times)
            if asyncio.iscoroutine(result):
                await result

    def _r_is_there(self) -> bool:
        """R has one hour only. In bundle 2 a stop may already have taken it out again."""
        filled = {f.symbol for f in self.desk.journal.fills.values()}
        goals = self.plan.goals.get("R", {})
        if self.plan.bundle == 2:
            return bool(goals) and all(s in filled for s in goals)
        return bool(goals) and all(
            self.desk.books.held("R", s) == Decimal(q) for s, q in goals.items()
        )

    def _slow(self, times: Mapping[str, int]) -> str:
        late = {s: ms for s, ms in times.items() if ms > PROTECTED}
        return ", ".join(f"{s} had its stop only after {ms} ms" for s, ms in late.items())

    def _t1(self, times: Mapping[str, int]) -> None:
        if not self._calm() or set(times) != set(self.pair):
            return
        if self._slow(times):
            return self.miss(self._slow(times))
        end = {}
        for symbol, position in self.desk.facts.positions.items():
            mmr, there = self.contracts[symbol][1].mmr, position.liquidation
            if mmr is not None and there is not None:
                ours = pieces.liquidation(position.quantity, position.average, LEVERAGE, mmr)
                end[symbol] = {"shown": str(there), "estimated": str(ours)}
        self._pass(protected_ms=dict(times), stops=self._shape(), liquidation=end)

    def _shape(self) -> dict[str, dict[str, Any]]:
        stops = [s for symbol in self.pair for s in self._stops_of(symbol)]
        return {
            s.symbol: {
                "kind": s.kind, "mode": s.mode, "trigger": s.trigger, "rises": s.rises,
                "quantity": str(s.quantity), "price": str(s.price),
            }
            for s in stops
        }  # fmt: skip

    def _t2(self, times: Mapping[str, int]) -> None:
        b = self.plan.b
        if self.desk.books.position(b) and self.seen is not None and not self._stops_of(b):
            self.plan.marks["bare"] = True
        if not self._calm():
            return
        since = live.hour_ms(self.plan.began)
        order = [p for at, p, s, _ in self.keep.posts if s == b and at >= since]
        if self.plan.marks.get("bare"):
            self.miss("a look showed the position without a stop")
        elif order != [STOP, CREATE]:
            self.miss("the stop was not moved once before the addition")
        elif self._slow(times):
            self.miss(self._slow(times))
        else:
            self._pass(order=["stop", "addition"], stops=self._shape())

    # T3: only through the runner's own way of changing a stop

    async def _t3(self, times: Mapping[str, int]) -> None:
        """(1) the price that is there, (2) one tick closer. Never (2) while (1) is unknown."""
        marks, link, b = self.plan.marks, self.link, self.plan.b
        stage = marks.setdefault("stage", "first")
        if b in link.unsure or not self._calm() or self.seen is None:
            return  # an unknown change is explained by the runner's own looks first
        if stage in ("first", "second"):
            await self._change_stop(stage)
            return
        if self.seen.at <= marks["at"]:
            return  # only a later look says what became of it
        (stop,) = self._stops_of(b)
        price, told = stop.price, marks["told"]
        if stage == "first asked":
            if price != Decimal(marks["price"]):
                self.miss("the stop moved although the same price was asked for")
            elif told in (bybit.SENT, bybit.SAME):
                marks["same"], marks["stage"] = told, "second"
            elif marks["tries"] < 2:
                marks["stage"] = "first"  # it is known by now that nothing has changed
            else:
                self.miss("the unchanged stop was never answered")
        elif price == Decimal(marks["wanted"]) and stop.id == marks["id"]:
            self._pass(same=marks["same"], closer=told, stops=self._shape())
        elif self.exchange.now() - marks["at"] > NAKED:
            self.miss("the closer stop did not appear")

    async def _change_stop(self, stage: str) -> None:
        """The price is chosen here. Whether it may leave is asked anew on the runner's way."""
        desk, b, marks = self.desk, self.plan.b, self.plan.marks
        (stop,) = self._stops_of(b)
        if stop.price is None or stop.price != desk.state.needed.get(b):
            return
        price = stop.price
        if stage == "second":
            price += self.contracts[b][1].tick.copy_sign(desk.books.position(b))
            if stop.price != Decimal(marks["price"]):
                return self.miss("the stop has moved between the two requests")
        before = dict(marks)
        marks |= {"stage": f"{stage} asked", "at": self.exchange.now(), "told": bybit.UNKNOWN}
        marks |= {"id": stop.id}
        if stage == "first":
            marks |= {"price": str(price), "tries": marks.get("tries", 0) + 1}
        else:
            marks["wanted"] = str(price)
        self._keep_plan()  # a program that ends here knows that something may have left
        told = await self._set_stop(live.SetStop(b, price), strict=True)
        if not told:  # nothing was sent; the next look tries again
            self.plan.marks = before
            return
        marks |= {"told": told, "at": self.exchange.now()}
        if told == bybit.REFUSED:
            self.miss("the exchange refused the stop")

    def _t4(self, times: Mapping[str, int]) -> None:
        if self._calm():
            b = self.plan.b
            left = abs(self.desk.books.position(b)) * self.quotes[b].last
            if self._slow(times):
                self.miss(self._slow(times))
            else:
                self._pass(left_usdt=str(left), protected_ms=times.get(b), stops=self._shape())

    def _t5(self, times: Mapping[str, int]) -> None:
        if not self._calm():
            return
        b, since = self.plan.b, live.hour_ms(self.plan.began)
        mine = [i for at, p, s, i in self.keep.posts if s == b and p == CREATE and at >= since]
        if len(mine) != 1 or self.desk.state.orders[mine[0]].kind != pieces.SAFE:
            return self.miss("it was not closed by one reduce-only order")
        size = abs(self.desk.state.orders[mine[0]].quantity)
        self._pass(reduce_only=str(size), usdt=str(size * self.quotes[b].last))

    def _t6(self, times: Mapping[str, int]) -> None:
        """One receipt was withheld by us. This is no failure of the exchange."""
        marks, desk = self.plan.marks, self.desk
        since = live.hour_ms(self.plan.began)
        sent = [(at, i) for at, p, _, i in self.keep.posts if p == CREATE and at >= since]
        if "lost" not in marks:
            if self.keep.withhold or not sent:
                return
            if self.store.told_about(sent[0][1]) != bybit.UNKNOWN:
                return self.miss("no receipt was withheld")
            marks["lost"], marks["lost_at"] = sent[0][1], sent[0][0]
        order = desk.state.orders[marks["lost"]]
        others = [at for at, i in sent if i != order.id]
        if order.final is None:
            if others:
                self.miss("another order left while one had no answer")
            return
        marks.setdefault("explained_at", self.exchange.now())
        if [i for _, i in sent].count(order.id) != 1:
            return self.miss("the order without an answer was sent again")
        if self._calm():
            exact = desk.journal.filled(order.id) == order.final == order.quantity
            if not exact or not others or min(others) < marks["lost_at"]:
                return self.miss("the order without an answer was not explained completely")
            self._pass(
                withheld_by="this program, not the exchange", sent_once=True, filled_once=True,
                explained_after_ms=marks["explained_at"] - marks["lost_at"],
                next_order_after_ms=min(others) - marks["lost_at"], protected_ms=dict(times),
            )  # fmt: skip

    def _t7(self, times: Mapping[str, int]) -> None:
        marks, desk, now = self.plan.marks, self.desk, self.exchange.now()
        if marks.get("killed"):
            return self._cut_off(marks, now)
        shape = {
            "held": {s: {k: str(v) for k, v in b.quantity.items()} for s, b in self._sides()},
            "stops": self._shape(), "orders": len(desk.state.orders),
        }  # fmt: skip
        if marks.get("started") not in (None, desk.started):  # another process than the asked one
            if not self._calm():
                return
            if shape != marks["shape"]:
                return self.miss("something was different after the restart")
            if "started inside this hour" not in desk.halts("D"):
                return self.miss("the restart did not hold back new risk")
            away = desk.started - marks["last"]
            if away <= AGAIN:
                marks["killed"] = away
            else:
                self.alert(f"it was away for {away} ms, too long to count")
                marks["started"] = None
            return
        if not self._calm():
            return
        minute = (now - live.hour_ms(feeds.hour_of(now))) // 60_000
        if marks.get("started") is None:
            if not 10 <= minute < 50:
                return  # the restart has to end in the hour in which it began
            self.alert("T7: kill this program now and start it again within one minute")
        marks |= {"started": desk.started, "shape": shape, "last": now}

    def _sides(self) -> list[tuple[str, ledger.Book]]:
        return [(s, self.desk.books.side[s]) for s in ledger.STRATEGIES]

    def _cut_off(self, marks: dict[str, Any], now: int) -> None:
        down, up = run.DOWN, f"{run.AGAIN}{run.DOWN}"
        told = "select count(*) from alerts where test = 0 and id > ? and text = ?"
        db = self.store.db
        if "cut" not in marks:
            if self.watcher.up:
                marks["from"] = db.execute("select coalesce(max(id), 0) from alerts").fetchone()[0]
                marks["cut"] = now
                self.cut(CUT)
            return
        if not self.watcher.up:
            marks["down"] = now - marks["cut"]
            if "the private stream is down" not in self.desk.halts("D"):
                self.miss("new risk was not held back without the stream")
            return
        if marks.get("down", 0) < CUT * 7 // 8:
            if now - marks["cut"] > 2 * CUT:  # this program was started again meanwhile
                del marks["cut"]
                marks.pop("down", None)
            return
        lost, back = (db.execute(told, (marks["from"], t)).fetchone()[0] for t in (down, up))
        if self.link.down:
            return
        if lost < 1 or back != 1:
            return self.miss(f"{lost} alerts about the failure and {back} about its end")
        self._pass(away_ms=marks["killed"], stream_down_ms=marks["down"], told=lost, told_over=back)

    def _t8a(self, times: Mapping[str, int]) -> None:
        a = self.plan.a
        if self._calm() and a not in self.desk.facts.positions and not self._stops_of(a):
            if feeds.hour_of(self.exchange.now()) != self.plan.began:
                return self.miss("the holdings cancelled out only after the settlement")
            r, d = (self.desk.books.held(s, a) for s in ledger.STRATEGIES)
            if r and r == -d:
                self._pass(r=str(r), d=str(d), position="0")

    def _t8b(self, times: Mapping[str, int]) -> None:
        a, marks, desk = self.plan.a, self.plan.marks, self.desk
        at = live.hour_ms(self.plan.began)
        paid = desk.journal.fundings.get(f"{a}@{at}")
        sent = [t for t, p, s, _ in self.keep.posts if p == CREATE and s == a and t >= at]
        if paid is None:
            if sent:
                self.miss("an order left before the settlement was known")
            return
        marks.setdefault("known", self.exchange.now())
        if not self._calm():
            return
        books, before = desk.journal.books(until=at), desk.journal.books(until=at - 1)
        shares = {s: books.side[s].funding - before.side[s].funding for s in ledger.STRATEGIES}
        if sum(shares.values()) or not all(shares.values()) and paid.rate:
            return self.miss("the two shares of the settlement do not cancel out")
        self._pass(
            shares={s: str(v) for s, v in shares.items()}, rate=str(paid.rate),
            known_after_ms=marks["known"] - at, protected_ms=dict(times), stops=self._shape(),
        )  # fmt: skip

    # T9: the only two executions that are not ours

    async def _t9(self, times: Mapping[str, int]) -> None:
        marks, now, look = self.plan.marks, self.exchange.now(), self.seen
        if "expected" not in marks:
            if self._calm():
                books = self.desk.books
                expected = [[s, str(-books.position(s))] for s in (self.plan.b, self.plan.a)]
                marks |= {"expected": expected, "orders": len(self.desk.state.orders)}
                marks |= {"asked": [], "ids": [], "proof": {}, "closed": []}
                self._ask_to_close(0)
            return
        if look is None:
            return
        if len(self.desk.state.orders) != marks["orders"]:
            return self.halt("this program sent an order after the closing by hand")
        found = await self._by_hand(look)
        if isinstance(found, str):
            return self.halt(found)
        if found and not self._money_fits(look):
            return
        if found and "first_at" not in marks:
            marks["first_at"] = found[0]
        if "first_at" in marks and "second" not in marks:
            hour = feeds.hour_of(marks["first_at"]) + 1  # nothing may buy it back in this one
            if now >= live.hour_ms(hour) + live.WINDOW and self.desk.state.planned >= hour:
                marks["second"] = now
                self._ask_to_close(1)
        if len(found) == 2:
            if not await self.nothing(look):
                marks.pop("empty", None)
            elif look.at - marks.setdefault("empty", look.at) > 2 * run.LAG:
                self._pass(closed_by_hand=2, bought_back=0, position="0", orders="0")
                self.end("T9 is over and the account is empty; it can be given back")

    def _money_fits(self, look: bybit.Look) -> bool:
        """Whether the closings by hand explain everything that the books of the desk do not."""
        marks, desk = self.plan.marks, self.desk
        waiting = desk.pending() or self.link.unsure or not self._settled()
        if waiting or any(e.closed is None for e in desk.journal.events.values()):
            marks.pop("empty", None)  # not known yet, which is neither a fit nor a difference
            return False
        why = self._difference(look)
        if not why:
            marks.pop("unequal", None)
            return True
        marks.pop("empty", None)
        if look.at - marks.setdefault("unequal", look.at) > NAKED:  # the lists may trail
            self.halt(f"the closings by hand do not explain the account: {why}")
        return False

    def _difference(self, look: bybit.Look) -> str:
        """The usual comparison, on a copy of the books that has the closings by hand as well.

        Which strategy they are given to changes nothing in the sum of both.
        """
        trial = copy.copy(self.desk)
        trial.journal = copy.deepcopy(self.desk.journal)
        trial._changed()
        now, positions = look.holdings, look.holdings.positions
        moved = sum(map(Decimal, self.link.moved.values()), ZERO)
        try:
            for fill in look.fills:
                if fill.id in self.desk.state.strange:
                    trial.journal.own(fill.order, "D")
                    trial.journal.add_fill(fill)
            books = trial.books
            if books.problems or books.net != {s: p.quantity for s, p in positions.items()}:
                return next(iter(books.problems), "the positions differ")
            return next(iter(trial.money(positions, now.wallet, moved, now.unrealised)), "")
        except (rules.Hold, ArithmeticError, LookupError) as problem:
            return f"it cannot be calculated ({guard.where(problem)})"

    def _ask_to_close(self, index: int) -> None:
        symbol, change = self.plan.marks["expected"][index]
        self.plan.marks["asked"].append(self.exchange.now())  # nothing before this can be meant
        self._keep_plan()
        side = "buy" if Decimal(change) > 0 else "sell"
        self.alert(
            f"T9: close {symbol} completely by hand now, with one market order "
            f"({side} {abs(Decimal(change))}), and nothing else"
        )

    async def _by_hand(self, look: bybit.Look) -> list[int] | str:
        """When the expected closings were over, in their order. A text: something else happened."""
        strange, orders = self.desk.state.strange, dict[str, list[ledger.Fill]]()
        marks, out = self.plan.marks, list[int]()
        fills = [f for f in look.fills if f.id in strange]
        if len(fills) != len(strange):
            return UNEXPECTED  # it cannot be read any more, or it is no execution
        for fill in fills:
            orders.setdefault(fill.order, []).append(fill)
        if len(orders) > len(marks["asked"]):
            whole = len(orders) == 2 and {f.symbol for f in fills} == set(self.pair)
            return "the second contract was closed too early" if whole else UNEXPECTED
        rows = zip(marks["expected"], marks["asked"], orders.items(), strict=False)
        for i, ((symbol, change), asked, (name, parts)) in enumerate(rows):
            total, wanted = sum((f.quantity for f in parts), ZERO), Decimal(change)
            last = max(f.at for f in parts)
            # A liquidation or ADL has its kind before its number, a stop is named by the exchange.
            if ":" in name or name in look.stopped or min(f.at for f in parts) < asked:
                return UNEXPECTED
            if any(f.symbol != symbol or f.quantity * wanted <= 0 for f in parts):
                return UNEXPECTED
            if abs(total) > abs(wanted):
                return UNEXPECTED
            if not self._one_order(i, name):
                return "another order than the one that was seen first"
            proven = total == wanted and await self._proven(name, symbol, wanted, asked)
            if proven is None:
                return "a closing that was not one market order by hand"
            if not proven:  # one order can arrive in parts, and its own row may come later
                return out if look.at - last < NAKED else "a closing that cannot be proven"
            out.append(last)
        return out

    async def _proven(self, name: str, symbol: str, wanted: Decimal, asked: int) -> bool | None:
        """Whether one market order by hand has closed it. False: not shown yet. None: no."""
        marks = self.plan.marks
        if name in marks["proof"]:
            return True
        try:
            order = await self.exchange.placed(symbol, name)
        except bybit.Unclear:
            return False
        if order is None or order.status in bybit.OPEN:
            return False
        if order.kind != "Market" or order.by not in BY_HAND or order.name or order.at < asked:
            return None
        if order.stop not in ORDINARY or order.status != "Filled":
            return None
        if order.quantity != wanted or order.filled != wanted:
            return None
        marks["proof"][name] = {"by": order.by, "at": order.at}
        marks["closed"].append(symbol)
        return True

    # bundle 2

    def _t10_t11(self, times: Mapping[str, int]) -> None:
        plan, desk, now = self.plan, self.desk, self.exchange.now()
        hour, seen = feeds.hour_of(now), plan.marks
        for symbol in self.pair:
            mark = seen.setdefault(symbol, {})
            held = {s: desk.books.held(s, symbol) for s in ledger.STRATEGIES}
            whole = all(held[s] == Decimal(plan.goals[s][symbol]) for s in held)
            if whole and symbol in times and self.seen and not desk.pending(symbol):
                if len(self._stops_of(symbol)) == 1 or not desk.books.position(symbol):
                    mark.setdefault("formed", now)
            stops = [
                e for e in desk.journal.events.values()
                if e.symbol == symbol and ledger.STOP in e.orders.values()
            ]  # fmt: skip
            if not stops or mark.get("result"):
                continue
            if "formed" not in mark:
                mark["result"] = "the stop fired before both books were there"
            elif stops[0].closed is not None and self._after_stop(symbol, stops[0], mark):
                after = feeds.hour_of(mark["stopped"]) + 1
                over = now >= live.hour_ms(after) + live.WINDOW
                if over and desk.state.planned >= after:
                    mark["looked"], mark["result"] = after, "passed"
        results = [seen[s].get("result") for s in self.pair]
        if all(results):
            bad = [f"{s}: {r}" for s, r in zip(self.pair, results, strict=True) if r != "passed"]
            if bad:
                self.miss("; ".join(bad))
            else:
                self._pass(**{s: seen[s] for s in self.pair})
                self.alert("bundle 2 passed; ask for finish to give the account back")
        elif hour >= plan.h0 + PATIENCE:
            waiting = [
                s for s in self.pair if "stopped" not in seen[s] and not seen[s].get("result")
            ]
            if waiting:
                self.miss(f"no stop fired within {PATIENCE} hours: {', '.join(waiting)}")

    def _after_stop(self, symbol: str, event: ledger.Event, mark: dict[str, Any]) -> bool:
        """Everything is sold, the books meet the account, and the contract is locked."""
        desk, now = self.desk, self.exchange.now()
        since = [i for _, p, s, i in self.keep.posts if s == symbol and p == CREATE]
        if "stopped" in mark:
            if len(since) != mark["sent"]:
                mark["result"] = "it was traded again after its stop"
                return False
            return True
        left = [desk.books.held(s, symbol) for s in ledger.STRATEGIES]
        if any(left) or symbol in desk.facts.positions or desk.trouble or desk.pending(symbol):
            return False
        fills = desk.journal.event_fills(event)
        until = desk.locked_until(symbol)
        if until <= now:
            mark["result"] = "the contract was not locked"
            return False
        size = sum((f.quantity for f in fills), ZERO)
        mark |= {
            "stopped": min(f.at for f in fills), "sent": len(since), "locked_until": until,
            "trigger": self._trigger(symbol),
            "price": str(sum((f.quantity * f.price for f in fills), ZERO) / size),
            "ids": {"orders": sorted({f.order for f in fills}), "seq": [f.seq for f in fills]},
        }  # fmt: skip
        return True

    def _trigger(self, symbol: str) -> str:
        """The price the stop was last asked to stand at."""
        asked = self.link.asked.get(symbol, [])
        with_orders = [
            o.stop for o in self.desk.state.orders.values() if o.symbol == symbol and o.stop
        ]
        return str(asked[-1][0]) if asked else str(with_orders[-1]) if with_orders else ""
