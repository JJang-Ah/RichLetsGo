"""The D121 live desk: what to do next, decided from facts that are handed in (M2-22e, PR 1).

Nothing here talks to an exchange. `Desk.step` takes the time, the exchange's answers and the
recorder's targets and returns what should be done; a later part will carry it out. The operating
values (K1-K12) are undecided, so `Limits` has no defaults. Times are UTC milliseconds.
"""

import json
from collections.abc import Mapping
from dataclasses import dataclass, field, fields, is_dataclass, replace
from decimal import Decimal
from typing import Any, Self

import d121_feed as feeds
import d121_live_books as ledger
import d121_live_orders as pieces
import d121_live_targets as targets
import d121_rules as rules
import d121_small as small

ZERO = Decimal(0)
HOUR = feeds.HOUR_MS
DAY = 24 * HOUR
WINDOW = 10 * 60_000  # new risk only in [h, h + 10 min)
ASK = 5_000  # between two looks at an unprotected position
REDUCE = 30_000  # unprotected for this long: get out
ESCALATE = 60_000
REPEAT = 60_000  # between two identical warnings
CLOSER = "the stop has to move closer to the real entry price"
UNEQUAL = "the books do not match"
DIFFERENT = ": the books and the exchange hold different quantities"
BEYOND = "the market already stands beyond a stop that is still open"
JUDGED = 26 * targets.WEEK
ORDER = (pieces.SAFE, pieces.EXIT_UP, pieces.ADD_DOWN, pieces.ADD)  # what goes first


@dataclass(frozen=True)
class Rest:
    """K12. How stops count as consecutive is undecided too; `gap` is one way to say it."""

    count: int
    gap: int  # ms between two stops that still belong together
    length: int  # ms


@dataclass(frozen=True)
class Limits:
    """Values the user decides. None is an explicit exception and never a default."""

    exposure: Decimal  # K1
    leverage: Decimal  # K2, only compared with the exchange's setting
    distance: Decimal  # K3
    buffer: Decimal  # D62's margin to the liquidation price
    daily: Decimal  # K4
    daily_basis: str  # "initial" or "day"
    fall: Decimal  # K5
    on_fall: str  # "keep" or "clean"
    outage: int | None  # K10, missed hours until a clean-up; None keeps and warns
    shares: Mapping[str, Decimal] | None  # K11, parts of the daily limit
    rest: Rest | None  # K12
    fee: Decimal  # kept aside per traded value
    quote_age: int  # ms
    tolerance: Decimal  # rounding allowed between the books and the account

    def __post_init__(self) -> None:
        if not (
            self.exposure > 0
            and self.leverage >= 1
            and 0 < self.distance < 1
            and 0 <= self.buffer < 1
            and 0 <= self.daily < 1
            and 0 < self.fall < 1
            and self.daily_basis in ("initial", "day")
            and self.on_fall in ("keep", "clean")
            and (self.outage is None or self.outage > 0)
            and (
                self.shares is None
                or set(self.shares) == set(ledger.STRATEGIES)
                and all(0 <= s <= 1 for s in self.shares.values())
                and sum(self.shares.values()) == 1
            )
            and (self.rest is None or min(self.rest.count, self.rest.gap, self.rest.length) > 0)
            and self.fee >= 0
            and self.quote_age > 0
            and self.tolerance >= 0
        ):
            raise rules.Hold("a limit is invalid")


# --- what is handed in ----------------------------------------------------------------------


@dataclass(frozen=True)
class Quote:
    last: Decimal
    mark: Decimal
    at: int


@dataclass(frozen=True)
class Contract:
    """Today's limits of a registered listing whose identity was checked."""

    spec: small.Spec
    tick: Decimal
    mmr: Decimal | None  # of the risk tier in use
    leverage: tuple[Decimal, Decimal] | None  # buy and sell
    trading: bool = True
    ends: int | None = None  # announced end of trading


@dataclass(frozen=True)
class Facts:
    """One consistent look at the account."""

    quotes: Mapping[str, Quote]
    contracts: Mapping[str, Contract]
    positions: Mapping[str, pieces.Position]
    stops: tuple[pieces.Stop, ...]
    wallet: Decimal  # now
    unrealised: Decimal
    deposits: Decimal  # net, since the activation
    complete: int  # executions and settlements are known up to here
    available: Decimal | None  # free for new orders by the exchange's own answer; None: unknown
    identified: bool  # account, environment and contracts were proven to be the right ones
    stream: bool = True
    clock: bool = True
    modes: bool = True  # one-way and isolated
    answered: bool = True  # False: positions and stops could not be read this time
    unsure: frozenset[str] = frozenset()  # a stop change without an answer
    settled: bool = True  # False: what the two books owe each other is not known yet
    heard: bool = True  # False: the user's commands cannot be read or kept
    compared: bool = True  # False: the open orders cannot be read, so one may not be ours


# --- what comes out -------------------------------------------------------------------------


@dataclass(frozen=True)
class Send:
    id: str
    symbol: str
    quantity: Decimal
    reduce_only: bool
    stop: Decimal | None  # a Full market stop on the last price


@dataclass(frozen=True)
class SetStop:
    symbol: str
    price: Decimal


@dataclass(frozen=True)
class Ask:
    symbol: str


@dataclass(frozen=True)
class Alert:
    text: str
    urgent: bool = False


Action = Send | SetStop | Ask | Alert


# --- saved state ----------------------------------------------------------------------------


@dataclass
class Order:
    id: str
    symbol: str
    quantity: Decimal
    kind: str
    stop: Decimal | None = None  # the stop that was asked for with it, which proves nothing yet
    final: Decimal | None = None  # what the exchange says was filled when it ended
    lost: bool = False  # no answer: it may still exist


@dataclass
class Ticket:
    """One strategy's change of one symbol in one hour, and how far it got."""

    strategy: str
    symbol: str
    hour: int
    weight: float
    safe_only: bool
    plan: list[Decimal] = field(default_factory=list)
    sent: list[str] = field(default_factory=list)
    closed: str = ""


@dataclass
class Watch:
    """A position whose protection is not proven. `since` never moves forward."""

    since: int
    asked: int = 0
    warned: bool = False
    urgent: bool = False
    beyond: int = -1  # time of the newest price beyond an open stop; only a later one clears it
    again: bool = False  # a reduction went out: look at what is left as soon as it has ended


@dataclass
class State:
    journal: ledger.Journal
    campaign: str  # the merge that registered the paper record
    start: int  # of the campaign
    first: int  # the Monday 00:00 whose decision is the first live one
    good: int  # last hour with valid targets
    base_wallet: Decimal  # of the account when it was activated
    activation: str = ""
    paused: bool = False
    planned: int = -1
    adjusted: dict[str, int] = field(default_factory=dict)  # R: symbol -> week done
    retried: dict[str, int] = field(default_factory=dict)  # R leftovers: symbol -> hour
    stuck: dict[str, list[str]] = field(default_factory=dict)  # leftovers that cannot be sent
    tickets: list[Ticket] = field(default_factory=list)
    orders: dict[str, Order] = field(default_factory=dict)
    needed: dict[str, Decimal] = field(default_factory=dict)  # the stop each position must have
    moving: dict[str, Decimal] = field(default_factory=dict)  # a closer stop before an addition
    moved: dict[str, int] = field(default_factory=dict)
    closest: dict[str, Decimal] = field(default_factory=dict)  # asked for while it was held
    stop_ids: dict[str, str] = field(default_factory=dict)
    watch: dict[str, Watch] = field(default_factory=dict)
    reduced: dict[str, int] = field(default_factory=dict)  # last reduction of the account
    warned: dict[str, int] = field(default_factory=dict)
    cleaning: list[str] = field(default_factory=list)
    clean_reason: str = ""
    clearing: bool = False  # everything has to go, also what an open order may still bring
    daily: dict[str, int] = field(default_factory=dict)  # account, R or D -> day it stopped
    peak: Decimal = ZERO  # for the limit; a confirmed resume moves it
    best: Decimal = ZERO  # for the record
    fallen: bool = False
    fall_version: int = 0
    verdict: dict[str, str] = field(default_factory=dict)  # the first valid result
    decided: str = ""  # the record behind the verdict after which the user went on
    strange: dict[str, str] = field(default_factory=dict)  # execution -> why it is not booked
    skipped: list[list[str]] = field(default_factory=list)
    corrections: list[dict[str, str]] = field(default_factory=list)
    reopened: dict[str, dict[str, str]] = field(default_factory=dict)

    @classmethod
    def begin(
        cls,
        capital: Decimal,
        rounding: Decimal,
        campaign: str,
        start: int,
        first: int,
        wallet: Decimal,
    ) -> Self:
        """A new account. `first` is fixed here once and never moves again."""
        if first < start or (first - start) % targets.WEEK:
            raise rules.Hold("the first live decision is a Monday of the campaign")
        if not campaign:
            raise rules.Hold("the campaign is unknown")
        if wallet < capital:
            raise rules.Hold("the account holds less than the capital")
        journal = ledger.Journal(capital, rounding)
        return cls(journal, campaign, start, first, first, wallet, peak=capital, best=capital)


KINDS = {
    c.__name__: c
    for c in (
        State,
        Order,
        Ticket,
        Watch,
        ledger.Journal,
        ledger.Fill,
        ledger.Funding,
        ledger.Event,
    )
}


def dump(value: Any) -> Any:
    """Plain JSON; every amount is text so that nothing is rounded."""
    if isinstance(value, Decimal):
        return {"$": str(value)}
    if is_dataclass(value) and not isinstance(value, type):
        body = {f.name: dump(getattr(value, f.name)) for f in fields(value)}
        return {"$kind": type(value).__name__, **body}
    if isinstance(value, dict):
        return {k: dump(v) for k, v in value.items()}
    return [dump(v) for v in value] if isinstance(value, list) else value


def load(value: Any) -> Any:
    if isinstance(value, list):
        return [load(v) for v in value]
    if not isinstance(value, dict):
        return value
    if set(value) == {"$"}:
        return Decimal(value["$"])
    body = {k: load(v) for k, v in value.items() if k != "$kind"}
    return KINDS[value["$kind"]](**body) if "$kind" in value else body


class OnePrice:
    """Lets the registered `wanted` size an order at the last price instead of an hourly open."""

    def __init__(self, price: Decimal) -> None:
        self.price = float(price)

    def bar(self, symbol: str, hour: int) -> tuple[float, float, float, float]:
        return self.price, self.price, self.price, self.price

    def funding(self, symbol: str, hour: int) -> float | None:
        return None

    def daily_turnover(self, symbol: str, hour: int) -> float:
        raise rules.Hold("a real order has a real cost")

    def delisted(self, symbol: str, hour: int) -> bool:
        return False


# --- the desk -------------------------------------------------------------------------------


class Desk:
    def __init__(self, limits: Limits, env: str, fingerprint: str, state: State, now: int):
        """`now` is when this process started; `fingerprint` names account, values and code."""
        self.limits, self.env, self.fingerprint = limits, env, fingerprint
        self.state, self.started = state, now
        self.journal = state.journal
        self._books: ledger.Books | None = None
        self._bases: dict[int, ledger.Books] = {}

    # what happened

    @property
    def books(self) -> ledger.Books:
        if self._books is None:
            self._books = self.journal.books()
        return self._books

    def _changed(self) -> None:
        self._books = None
        self._bases = {}

    def know_stop(self, stop_id: str, symbol: str) -> None:
        """Remember a stop order of ours, so that its fills are recognised."""
        self.state.stop_ids[stop_id] = symbol

    def record(self, fill: ledger.Fill, now: int) -> None:
        """Book one execution. A stop's fill opens an account event; a stranger's is not shared."""
        state, journal = self.state, self.journal
        owned, expected = fill.order in journal.owners, self._contract_of(fill.order)
        if expected != fill.symbol and not (owned and expected is None):
            state.strange[fill.id] = (
                "belongs to no order of ours"
                if expected is None
                else f"is of {fill.symbol} but its order is of {expected}"
            )
            return
        if not owned:
            journal.own(fill.order, journal.begin(fill.symbol, ledger.STOP).id, ledger.STOP)
        state.strange.pop(fill.id, None)
        known = state.orders.get(fill.order)
        if known is not None and fill.id not in journal.fills:
            total = journal.filled(fill.order) + fill.quantity
            if fill.quantity * known.quantity <= 0 or abs(total) > abs(known.quantity):
                raise rules.Hold(f"{fill.order} was filled in a way it was not ordered")
        before, was = self.books, {e.id: e.revision for e in journal.events.values()}
        turned = before.position(fill.symbol)
        new = journal.add_fill(fill)
        self._changed()
        if not new:
            return
        for event in journal.events.values():
            if event.revision != was.get(event.id, event.revision):
                state.reopened.setdefault(event.id, self._amounts(before, event.symbol))
        net = self.books.position(fill.symbol)
        if not net or net * turned < 0:
            state.needed.pop(fill.symbol, None)
            state.moving.pop(fill.symbol, None)
            state.closest.pop(fill.symbol, None)
        if not net:
            state.watch.pop(fill.symbol, None)
        else:
            if known is not None and known.stop is not None and net * fill.quantity > 0:
                old = state.needed.get(fill.symbol)  # a better entry price never loosens it
                state.needed[fill.symbol] = pieces.tighter(net, known.stop, old)
            seen = fill.at if fill.at < self.started else now
            state.watch.setdefault(fill.symbol, Watch(seen))
        if known is not None and known.final is not None:
            if abs(journal.filled(known.id)) > abs(known.final):
                known.final, known.lost = None, True  # it had not ended like that: ask again

    def _contract_of(self, order: str) -> str | None:
        """The contract that an order of ours was made for."""
        if order in self.state.orders:
            return self.state.orders[order].symbol
        event = self.journal.events.get(self.journal.owners.get(order, ""))
        return event.symbol if event else self.state.stop_ids.get(order)

    def settle(self, funding: ledger.Funding) -> None:
        self.journal.add_funding(funding)
        self._changed()

    def unsettle(self, name: str) -> None:
        """Take back a settlement between the books: a late fill shows a real position there.

        Only one of our own. What the exchange has paid or charged stays, whatever its name.
        """
        paid = self.journal.fundings.get(name)
        if paid is None:
            return
        if paid.amount is not None or name != f"{paid.symbol}@{paid.at}":
            raise rules.Hold(f"{name} is a settlement of the account itself")
        del self.journal.fundings[name]
        self._changed()

    def finish(self, order: str, filled: Decimal) -> None:
        """The exchange has ended this order. It counts as done once its executions are here."""
        known = self.state.orders[order]
        if filled * known.quantity < 0 or abs(filled) > abs(known.quantity):
            raise rules.Hold(f"{order} was filled in a way it was not ordered")
        if known.final is not None and known.final != filled:
            raise rules.Hold(f"{order} ended twice")
        known.final, known.lost = filled, False

    def lose(self, order: str) -> None:
        """No answer. It is not sent again and stays reserved until the exchange explains it.

        That stops all new risk (L13), so no order that is half done goes on afterwards either.
        """
        if self.state.orders[order].final is None:
            self.state.orders[order].lost = True
            for ticket in self._halfway():
                self._close(ticket, "an order had no answer")

    def pending(self, symbol: str | None = None) -> list[Order]:
        return [
            o
            for o in self.state.orders.values()
            if (symbol is None or o.symbol == symbol)
            and (o.final is None or self.journal.filled(o.id) != o.final)
        ]

    # what the user decides

    def activate(self) -> None:
        self.state.activation = self.fingerprint

    def resume(
        self, version: int, peak: Decimal, seen: Decimal, now: Decimal, off: Decimal
    ) -> None:
        """D48 and D84: only for the stop and the equity that the user really looked at."""
        state = self.state
        if not state.fallen or version != state.fall_version or peak != state.best:
            raise rules.Hold("this confirmation belongs to another stop")
        if abs(now - seen) > off:
            raise rules.Hold("the equity has moved since the confirmation was shown")
        state.fallen, state.peak = False, now
        state.fall_version += 1

    def hear_verdict(self, result: Mapping[str, Any], now: int) -> None:
        """K8: keep the first valid result of d121_verdict.py. It changes nothing by itself."""
        state, end = self.state, self._end()
        about = {
            "campaign": state.campaign,
            "from": feeds.stamp(state.start + 1),
            "to": feeds.stamp(state.start + 1 + JUDGED),
        }
        kept = {k: str(result.get(k)) for k in (*about, "record_sha256", "verdict")}
        digest = kept["record_sha256"]
        if {k: result.get(k) for k in about} != about:
            raise rules.Hold("this verdict belongs to another campaign")
        if now < end + HOUR:
            raise rules.Hold("this campaign cannot be judged yet")
        if len(digest) != 64 or set(digest) - set("0123456789abcdef"):
            raise rules.Hold("this verdict does not name its record")
        if kept["verdict"] not in ("PASS", "FAIL", "UNDECIDED"):
            raise rules.Hold("this is not a verdict")
        if state.verdict and state.verdict != kept:
            raise rules.Hold("this campaign already has another verdict")
        state.verdict = kept

    def go_on(self, record_sha256: str, now: int) -> None:
        """K8: the user's own decision, made for the passed verdict that was shown."""
        verdict = self.state.verdict
        if now < self._end() + HOUR or verdict.get("verdict") != "PASS":
            raise rules.Hold("only a passed verdict lets the user go on")
        if record_sha256 != verdict["record_sha256"]:
            raise rules.Hold("this decision was made for another verdict")
        self.state.decided = record_sha256

    def _end(self) -> int:
        return hour_ms(self.state.start + 1 + JUDGED)

    def _unjudged(self) -> bool:
        verdict = self.state.verdict
        return self.now >= self._end() and not (
            self.now >= self._end() + HOUR
            and verdict.get("verdict") == "PASS"
            and verdict.get("campaign") == self.state.campaign
            and self.state.decided == verdict["record_sha256"]
        )

    # one look

    def step(
        self, now: int, facts: Facts, signal: targets.Targets | targets.Missing
    ) -> list[Action]:
        """Protection first, then account events, then at most one strategy order."""
        if not facts.identified:  # whatever it says may be about another account
            facts = replace(facts, answered=False)
        self.now, self.facts, self.out = now, facts, list[Action]()
        self.hour = feeds.hour_of(now)
        self.signal = signal
        if isinstance(signal, targets.Targets):
            if signal.campaign != self.state.campaign:
                self.signal = targets.Missing("the targets belong to another campaign")
            elif signal.hour != self.hour:
                self.signal = targets.Missing("the targets belong to another hour")
            else:
                self._outage(self.missed())  # windows that closed before these targets came
                self.state.good = max(self.state.good, self.hour)
        self.trouble = self._compare()
        self._protect()
        self._events()
        self._measure()
        self._cleanups()
        self._trade()
        # A reduction of the account comes before any change of the stop of what will be left.
        going = {
            a.symbol
            for a in self.out
            if isinstance(a, Send) and self.journal.owners[a.id] not in ledger.STRATEGIES
        }
        return [a for a in self.out if not (isinstance(a, SetStop) and a.symbol in going)]

    def _warn(self, key: str, text: str, urgent: bool = False) -> None:
        last = self.state.warned.get(key)
        if last is None or self.now - last >= REPEAT:
            self.state.warned[key] = self.now
            self.out.append(Alert(text, urgent))

    def _matches(self, symbol: str) -> bool:
        position = self.facts.positions.get(symbol)
        held = position.quantity if position else ZERO
        return self.facts.answered and self.books.position(symbol) == held

    def money(
        self,
        positions: Mapping[str, pieces.Position],
        wallet: Decimal,
        deposits: Decimal,
        unrealised: Decimal,
    ) -> list[str]:
        """Where the account's money differs from the books. The quantities have to be equal."""
        out, limit = [], self.limits.tolerance
        averages = {s: p.average for s, p in positions.items() if p.quantity}
        moved = wallet - self.state.base_wallet - deposits
        if abs(self.books.wallet(averages) - self.journal.capital - moved) > limit:
            out.append("the books and the wallet differ")
        # One price per symbol; where the strategies cancel out, any price gives the same sum.
        marks = {s: ledger.ZERO for s in self.books.symbols()}
        marks |= {s: p.mark for s, p in positions.items()}
        equity = self.books.equity(marks) - self.journal.capital
        if abs(equity - moved - unrealised) > limit:
            out.append("the books and the account's equity differ")
        return out

    def _compare(self) -> list[str]:
        """L25-2. While an order is open its fills may still be on their way."""
        facts, state, out = self.facts, self.state, list(self.books.problems)
        out += [f"execution {i} {why}" for i, why in state.strange.items()]
        busy = {o.symbol for o in self.pending()}
        if not facts.answered:
            self._warn("answer", "the account did not answer", True)
            return [*out, "the account did not answer"]
        for symbol in sorted(set(self.books.net) | set(facts.positions)):
            if symbol not in busy and not self._matches(symbol):
                out.append(f"{symbol}{DIFFERENT}")
        if not out and not busy:
            out += self.money(facts.positions, facts.wallet, facts.deposits, facts.unrealised)
        for text in out:
            self._warn(text, text, True)
        return out

    def _marks(self) -> dict[str, Decimal] | None:
        out = {}
        for symbol in self.books.symbols():
            quote = self._quote(symbol)
            if quote is None:
                return None
            out[symbol] = quote.mark
        return out

    def _quote(self, symbol: str) -> Quote | None:
        quote = self.facts.quotes.get(symbol)
        if quote is None or not (quote.last > 0 and quote.mark > 0):
            return None
        return quote if 0 <= self.now - quote.at <= self.limits.quote_age else None

    # protection (L19)

    def _unprotected(self, symbol: str) -> str:
        """Why the whole latest position is not proven to be protected; empty when it is."""
        position, contract = self.facts.positions.get(symbol), self.facts.contracts.get(symbol)
        if position is None or not self._matches(symbol):
            return "the position is not confirmed"
        if contract is None:
            return "the contract is unknown"
        state, net = self.state, position.quantity
        price = pieces.stop_price(
            net, position.average, self.limits.distance, contract.tick, state.needed.get(symbol)
        )
        end = position.liquidation
        if end is None and contract.mmr is not None:
            self._warn(f"liquidation {symbol}", f"{symbol}: the liquidation price is estimated")
            end = pieces.liquidation(net, position.average, self.limits.leverage, contract.mmr)
        if end is None or (position.average - end) * net <= 0:
            return "the liquidation price is unknown"
        edge = pieces.nearest_allowed(net, position.average, end, self.limits.buffer)
        price = pieces.tighter(net, price, pieces.align(net, edge, contract.tick))
        state.needed[symbol] = price
        loose = edge  # a stop at this price still comes before the liquidation
        whole = [s for s in self.facts.stops if s.symbol == symbol]
        whole = [s for s in whole if pieces.covers(s, position, loose)]
        found = [s.price for s in whole if pieces.covers(s, position, price) and s.price]
        for stop in whole:
            self.know_stop(stop.id, symbol)
        quote, watch = self._quote(symbol), state.watch.get(symbol)
        beyond = watch.beyond if watch is not None else -1
        if quote is None or quote.at <= beyond:
            doubted = beyond >= 0  # neither a missing nor an earlier price settles anything
        else:
            doubted = any(pieces.passed(net, p, quote.last) for p in found)
        if found and doubted:
            return BEYOND  # it fires right now or is not what it seems
        for p in found:
            state.needed[symbol] = pieces.tighter(net, p, state.needed[symbol])
        if found:
            return ""
        return CLOSER if whole else "no stop covers the whole position"

    def _protect(self) -> None:
        state = self.state
        for symbol in list(state.watch):
            if not self.books.position(symbol):
                del state.watch[symbol]
        for symbol in sorted(self.books.net):
            why = self._unprotected(symbol)
            if not why:
                state.watch.pop(symbol, None)
                continue
            watch = state.watch.setdefault(symbol, Watch(self.now))
            quote = self._quote(symbol)
            if why == BEYOND and quote is not None:
                watch.beyond = max(watch.beyond, quote.at)  # `since` stays where it is
            elapsed, unsure = self.now - watch.since, symbol in self.facts.unsure
            if not watch.warned:
                watch.warned = True
                self.state.warned[f"stop {symbol}"] = self.now
                self.out.append(Alert(f"{symbol}: {why}", why != CLOSER))
            if elapsed >= ESCALATE and not watch.urgent:
                watch.urgent = True
                self.state.warned[f"stop {symbol}"] = self.now
                self.out.append(Alert(f"{symbol} is still unprotected after 60 s: {why}", True))
            self._warn(f"stop {symbol}", f"{symbol}: {why}", True)
            # Look, then reduce, and only then a stop for what is left (L19-3).
            reducing = any(
                self.journal.owners[o.id] not in ledger.STRATEGIES for o in self.pending(symbol)
            )
            look = not watch.asked or self.now - watch.asked >= ASK
            if look or (watch.again and not reducing):
                look, watch.again, watch.asked = True, False, self.now
                self.out.append(Ask(symbol))
            if elapsed >= REDUCE or (why != BEYOND and self._too_late(symbol)):
                reducing = self._reduce(symbol, ledger.EMERGENCY) or reducing
            if look and not (reducing or unsure or why == BEYOND):
                price = self._repair(symbol)
                if price is not None:
                    self.out.append(SetStop(symbol, price))

    def _repair(self, symbol: str) -> Decimal | None:
        """The stop to ask for: never looser than one already asked for, never already passed."""
        quote, net = self._quote(symbol), self.books.position(symbol)
        needed = self.state.needed.get(symbol)
        if needed is None or not self._matches(symbol):
            return None
        for price in (pieces.tighter(net, needed, self.state.closest.get(symbol)), needed):
            if quote is None or not pieces.passed(net, price, quote.last):
                return price
        return None

    def _too_late(self, symbol: str) -> bool:
        """The stop this position needs has already been passed, so it cannot be placed."""
        quote, needed = self._quote(symbol), self.state.needed.get(symbol)
        return (
            quote is not None
            and needed is not None
            and self._matches(symbol)
            and pieces.passed(self.books.position(symbol), needed, quote.last)
        )

    def _reduce(self, symbol: str, kind: str) -> bool:
        """A reduce-only market order of the account for everything that is left. True if sent."""
        if not self.facts.identified:
            return False  # never into an account that may be another one
        mine = [o for o in self.pending(symbol) if o.id in self.journal.owners]
        if any(self.journal.owners[o.id] not in ledger.STRATEGIES for o in mine):
            return False  # the last one has to be explained first
        if self.now - self.state.reduced.get(symbol, self.now - ASK) < ASK:
            return False  # a refused order is not repeated at once
        net, contract = self.books.position(symbol), self.facts.contracts.get(symbol)
        position = self.facts.positions.get(symbol)
        size = abs(net)
        if self.facts.answered:  # never more than the exchange says is there
            there = position.quantity if position else ZERO
            size = min(size, abs(there)) if there * net > 0 else ZERO
        elif contract is None:
            return False  # an estimate from the books needs a proven contract at least
        if contract is not None and contract.spec.largest > 0:
            size = min(size, contract.spec.largest)
        if not size:
            return False
        event, index = self.journal.begin(symbol, kind), 0
        while (name := pieces.order_id(self.env, "A", self.hour, index, symbol)) in (
            self.state.orders
        ):
            index += 1
        self.state.reduced[symbol] = self.now
        order = Order(name, symbol, size.copy_sign(-net), kind)
        self.state.orders[name] = order
        self.journal.own(name, event.id, kind)
        self._changed()
        self.out.append(Send(name, symbol, order.quantity, True, None))
        if symbol in self.state.watch:
            self.state.watch[symbol].again = True
        return True

    # account events (L20)

    def _amounts(self, now: ledger.Books, symbol: str) -> dict[str, str]:
        return {
            f"{s} {name}": str(value)
            for s in ledger.STRATEGIES
            for name, value in (
                ("cash", now.side[s].cash),
                ("quantity", now.held(s, symbol)),
            )
        }

    def _events(self) -> None:
        journal, state = self.journal, self.state
        for event in list(journal.events.values()):
            symbol = event.symbol
            if event.closed is not None or self.pending(symbol) or not self._matches(symbol):
                continue
            if any(s.active and s.id in event.orders for s in self.facts.stops):
                continue  # the stop is still filling
            if self.books.position(symbol):
                if event.kind == ledger.CLEAN or any(
                    k != ledger.STOP for k in event.orders.values()
                ):
                    clean = event.kind == ledger.CLEAN  # a stop is never counted twice
                    self._reduce(symbol, ledger.CLEAN if clean else ledger.EMERGENCY)
                    continue
                if symbol in state.watch:
                    continue  # what the stop left has to be protected or sold first
            mark, at = None, 0
            r, d = (self.books.held(s, symbol) for s in ledger.STRATEGIES)
            if event.kind == ledger.CLEAN and r and not r + d and event.mark is None:
                quote, contract = self._quote(symbol), self.facts.contracts.get(symbol)
                if quote is not None and contract is not None and contract.trading:
                    mark, at = quote.mark, quote.at
            try:
                journal.close(event, mark, at)
            except rules.Hold as hold:
                self._warn(f"event {event.id}", f"{symbol} cannot be settled: {hold}", True)
                continue
            self._changed()
            was = state.reopened.pop(event.id, None)
            if was is not None:
                now = self._amounts(self.books, symbol)
                gap = {k: str(Decimal(now[k]) - Decimal(was[k])) for k in now}
                state.corrections.append({"event": event.id, "revision": str(event.revision)} | gap)

    def clean(self, symbols: list[str], reason: str) -> None:
        """Settle these symbols for the account. Once begun it runs to the end."""
        self.state.cleaning = sorted(set(self.state.cleaning) | set(symbols))
        self.state.clean_reason = reason

    def _cleanups(self) -> None:
        state = self.state
        for symbol in self.books.symbols():
            contract = self.facts.contracts.get(symbol)
            if contract and contract.ends is not None and self.now >= contract.ends - HOUR:
                self.clean([symbol], "delisting")
        if state.fallen and self.limits.on_fall == "clean":
            self.clear("drawdown")
        if isinstance(self.signal, targets.Missing):
            self._outage(self.missed())
        if state.clearing:  # also what a late fill has brought since the last look
            self.clean(self.books.symbols(), state.clean_reason)
        for symbol in list(state.cleaning):
            if symbol not in self.books.symbols() and not self.journal.open_event(symbol):
                state.cleaning.remove(symbol)
            elif not self.pending(symbol) and self._matches(symbol) and not self.trouble:
                if self.journal.open_event(symbol) is None:
                    self.journal.begin(symbol, ledger.CLEAN)
        self._events()
        if not (self._unsettled() or state.cleaning or self.trouble):
            state.clearing = False

    def _unsettled(self) -> bool:
        events = self.journal.events.values()
        return bool(self.books.symbols() or self.pending() or any(e.closed is None for e in events))

    def clear(self, reason: str) -> None:
        """Bring the whole account to nothing. It ends only when nothing can come any more."""
        if self._unsettled() and not self.state.clearing:
            self.state.clearing, self.state.clean_reason = True, reason

    def _outage(self, hours: int) -> None:
        """K10, once this many windows in a row have closed without targets."""
        if self.limits.outage is not None and hours >= self.limits.outage:
            self.clear("outage")

    def missed(self) -> int:
        """Hours in a row without targets. The current one counts once its window has passed."""
        over = self.now - hour_ms(self.hour) >= WINDOW
        return max(self.hour - self.state.good - (0 if over else 1), 0)

    # limits (K4, K5, K8, K11, K12)

    def _base(self, day: int) -> ledger.Books:
        if day not in self._bases:
            self._bases[day] = self.journal.books(until=day * DAY)
        return self._bases[day]

    def _measure(self) -> None:
        state, limits, day = self.state, self.limits, self.now // DAY
        marks = self._marks()
        self.equity = None if marks is None else self.books.equity(marks)
        self.day_known = self.facts.complete >= day * DAY
        if marks is None or self.equity is None:
            return
        if self.day_known:
            base = self._base(day)
            whole = base.wallet()
            limit = limits.daily * (self.journal.capital if self._initial else whole)
            if max(ZERO, whole - self.equity) >= limit:
                state.daily["account"] = day
            split = self.facts.settled and not self.books.side[ledger.LOOSE].quantity
            if limits.shares is not None and split:
                for name, share in limits.shares.items():
                    lost = base.side[name].wallet() - self.books.side[name].equity(marks)
                    if max(ZERO, lost) >= limit * share:
                        state.daily[name] = day
        state.peak, state.best = max(state.peak, self.equity), max(state.best, self.equity)
        if not state.fallen and self.equity <= state.peak * (1 - limits.fall):
            state.fallen = True
            state.fall_version += 1
            self._warn("fall", "the drawdown limit is reached; only the user can resume", True)

    @property
    def _initial(self) -> bool:
        return self.limits.daily_basis == "initial"

    def resting(self) -> bool:
        """K12, counted from the journal, so repeats, restarts and corrections change nothing."""
        rest = self.limits.rest
        if rest is None:
            return False
        run, last, until = 0, None, 0
        for at in self.journal.stops():
            run = run + 1 if last is not None and at - last <= rest.gap else 1
            last = at
            if run >= rest.count:
                until = max(until, at + rest.length)
        return self.now < until

    def halts(self, strategy: str) -> list[str]:
        """Everything that forbids new risk now, whatever the symbol (L15)."""
        state, day = self.state, self.now // DAY
        checks = {
            "locked": state.activation != self.fingerprint or not state.activation,
            "paused by the user": state.paused,
            "the private stream is down": not self.facts.stream,
            "the clock is off": not self.facts.clock,
            "the account is not one-way and isolated": not self.facts.modes,
            "the available margin is unknown": self._available() is None,
            "a settlement is not known": not self.facts.settled,
            "the user's commands cannot be read": not self.facts.heard,
            "the open orders cannot be compared": not self.facts.compared,
            "no targets": isinstance(self.signal, targets.Missing),
            UNEQUAL: bool(self.trouble),
            "an order has no answer": any(o.lost for o in state.orders.values()),
            "an account event is open": any(e.closed is None for e in self.journal.events.values()),
            "a clean-up is running": bool(state.cleaning) or state.clearing,
            "a price is missing or old": self.equity is None,
            "the day's starting money is unknown": not self.day_known,
            "daily loss": state.daily.get("account") == day,
            "daily loss of the strategy": state.daily.get(strategy) == day,
            "drawdown": state.fallen,
            "resting after stops": self.resting(),
            "waiting for the verdict": self._unjudged(),
            "started inside this hour": self.started > hour_ms(self.hour),
        }
        return [name for name, true in checks.items() if true]

    # strategy orders (L5-L7, L10, L11)

    def _trade(self) -> None:
        state = self.state
        if self.hour <= state.first:
            return  # before the first live order
        for ticket in state.tickets:
            if ticket.hour != self.hour and not ticket.closed:
                self._close(ticket, "the hour is over")
        for ticket in self._halfway():
            why = self._interrupted(ticket)
            if why:
                self._close(ticket, why)
        if isinstance(self.signal, targets.Missing):
            if not self.signal.waiting or self.now - hour_ms(self.hour) >= WINDOW:
                self._warn("targets", f"no targets: {self.signal}", True)
            return
        if state.planned != self.hour:
            state.planned = self.hour
            state.tickets = self._plan(self.signal)
        if any(not o.lost for o in self.pending()):
            return  # one at a time
        ready = []
        for ticket in state.tickets:
            if not ticket.closed:
                piece = self._piece(ticket)
                if piece is not None:
                    ready.append((ticket, *piece))
        for ticket, quantity, kind in sorted(ready, key=lambda x: ORDER.index(x[2])):
            if self._try(ticket, quantity, kind):
                return

    def _halfway(self) -> list[Ticket]:
        """Tickets with a piece out and another one to come."""
        tickets = self.state.tickets
        return [t for t in tickets if not t.closed and 0 < len(t.sent) < len(t.plan)]

    def _interrupted(self, ticket: Ticket) -> str:
        """Any stop between two pieces ends the rest for good, even when it is over soon (L6)."""
        symbol, last = ticket.symbol, ticket.sent[-1]
        halts, watch = self.halts(ticket.strategy), set(self.state.watch)
        position = self.facts.positions.get(symbol)
        before = self.books.position(symbol) - self.journal.filled(last)
        if (
            self.facts.answered
            and self.trouble == [symbol + DIFFERENT]
            and (position.quantity if position else ZERO) == before
        ):  # the exchange does not show the last piece yet: that is waiting for it, not a stop
            halts, watch = [h for h in halts if h != UNEQUAL], watch - {symbol}
        return halts[0] if halts else "a position is not proven to be protected" if watch else ""

    def _plan(self, signal: targets.Targets) -> list[Ticket]:
        """D every hour, R once a week, and what R could not sell of a symbol it left."""
        state, out = self.state, []
        opening = self.hour == signal.week + 1
        held = self.books.side["R"].quantity
        for symbol in sorted(set(signal.strength) | set(held)):
            weight = signal.strength.get(symbol, 0.0)
            if state.adjusted.get(symbol) != signal.week:
                state.adjusted[symbol] = signal.week
                state.stuck.pop(symbol, None)
                state.retried[symbol] = self.hour
                out.append(Ticket("R", symbol, self.hour, weight, not opening))
            elif not weight and state.retried.get(symbol) != self.hour:
                if state.stuck.get(symbol) != self._signature(symbol):
                    state.retried[symbol] = self.hour
                    out.append(Ticket("R", symbol, self.hour, 0.0, True))
        held = self.books.side["D"].quantity
        for symbol in sorted(set(signal.confidence) | set(held)):
            weight = signal.confidence.get(symbol, 0.0)
            out.append(Ticket("D", symbol, self.hour, weight, False))
        return out

    def _signature(self, symbol: str) -> list[str]:
        """What would have to change before an order that could not be sent is worth a new try."""
        contract = self.facts.contracts.get(symbol)
        held = [str(self.books.held(s, symbol)) for s in ledger.STRATEGIES]
        return [*held, str(contract and (contract.spec, contract.trading))]

    def _close(self, ticket: Ticket, reason: str) -> None:
        ticket.closed = reason
        self.state.moving.pop(ticket.symbol, None)
        if reason not in ("nothing to do", "done"):
            row = [str(ticket.hour), ticket.strategy, ticket.symbol, str(len(ticket.sent)), reason]
            self.state.skipped.append(row)

    def _change(self, ticket: Ticket, quote: Quote, spec: small.Spec) -> tuple[Decimal, str]:
        """The registered sizing at the latest price, for one strategy and one symbol."""
        marks = self._marks()
        if marks is None:
            return ZERO, ""
        symbol, held = ticket.symbol, {}
        for name in ledger.STRATEGIES:
            side = self.books.side[name]
            mine = {symbol: side.quantity[symbol]} if symbol in side.quantity else {}
            held[name] = small.Book(max(side.equity(marks), ZERO), mine)
        account = small.SmallAccount(self.hour, self.journal.capital, held)
        goals = {s: {symbol: ticket.weight} if s == ticket.strategy else None for s in held}
        orders, skips = account.wanted(OnePrice(quote.last), {symbol: spec}, goals)
        if orders:
            return orders[0].quantity, ""
        return ZERO, skips[0].reason if skips else "nothing to do"

    def _piece(self, ticket: Ticket) -> tuple[Decimal, str] | None:
        """The next piece by what is really held now, or None to wait or because it is over."""
        symbol, journal, sent = ticket.symbol, self.journal, len(ticket.sent)
        if journal.open_event(symbol) or symbol in self.state.cleaning:
            self._close(ticket, "an account event")
            return None
        if self.pending(symbol):
            return None  # no answer yet: nothing more for this symbol
        contract, quote = self.facts.contracts.get(symbol), self._quote(symbol)
        held, net = self.books.held(ticket.strategy, symbol), self.books.position(symbol)
        if not self._matches(symbol) or self.trouble or contract is None or quote is None:
            return None
        if not sent:
            change, why = self._change(ticket, quote, contract.spec)
            if not change:
                if why:
                    self._close(ticket, why)
                return None
            ticket.plan = pieces.split(held, net, change)
        else:
            last = self.state.orders[ticket.sent[-1]]
            if last.final != last.quantity:
                self._close(ticket, "the piece before was not filled")
                return None
            if sent == len(ticket.plan):
                self._close(ticket, "done")
                return None
            rest = sum(ticket.plan[sent:], ZERO)
            if pieces.split(held, net, rest) != ticket.plan[sent:]:
                self._close(ticket, "the holdings changed")
                return None
        piece = ticket.plan[sent]
        return piece, pieces.classify(held, net, piece)

    def _try(self, ticket: Ticket, quantity: Decimal, kind: str) -> bool:
        """Send the piece, or close the ticket when it can never go. True when something is out."""
        symbol, spec = ticket.symbol, self.facts.contracts[ticket.symbol].spec
        size, stop = abs(quantity), None
        if size < spec.minimum or size % spec.step or size > spec.largest:
            self._skip(ticket, "quantity")
            return False
        if not self.facts.contracts[symbol].trading:
            self._skip(ticket, "not trading")
            return False
        if kind != pieces.SAFE:
            if ticket.safe_only:
                self._skip(ticket, "only a safe reduction was allowed")
                return False
            if not 0 <= self.now - hour_ms(self.hour) < WINDOW:
                self._close(ticket, "the window is over")
                return False
            halts = self.halts(ticket.strategy)
            if halts:
                if ticket.sent:
                    self._close(ticket, halts[0])
                return False
            if self.state.watch:
                return False  # protection is being checked; the window decides
            reason, stop = self._judge(ticket, quantity, kind)
            if reason:
                self._close(ticket, reason)
                return False
            if stop is not None and not self._stop_first(symbol, stop):
                return True  # the closer stop goes before the addition
        name = pieces.order_id(self.env, ticket.strategy, self.hour, len(ticket.sent), symbol)
        if name in self.state.orders:
            raise rules.Hold(f"{name} was already sent")
        self.state.orders[name] = Order(name, symbol, quantity, kind, stop)
        self.journal.own(name, ticket.strategy)
        self.journal.steps[symbol] = spec.step
        ticket.sent.append(name)
        self.state.moving.pop(symbol, None)
        self.out.append(Send(name, symbol, quantity, pieces.reduce_only(kind), stop))
        return True

    def _skip(self, ticket: Ticket, reason: str) -> None:
        if ticket.strategy == "R" and not ticket.weight:
            self.state.stuck[ticket.symbol] = self._signature(ticket.symbol)
        self._close(ticket, reason)

    def _judge(self, ticket: Ticket, quantity: Decimal, kind: str) -> tuple[str, Decimal | None]:
        """Every limit on new risk, by what would be held once the piece is filled."""
        symbol, limits = ticket.symbol, self.limits
        contract, quote = self.facts.contracts[symbol], self.facts.quotes[symbol]
        price, net = quote.last, self.books.position(symbol)
        if contract.ends is not None:
            return "the contract is ending", None
        if self.now < self.locked_until(symbol):
            return "locked after an account event", None
        if abs(quantity) * price < contract.spec.notional:
            return "notional", None
        if contract.leverage != (limits.leverage, limits.leverage):
            return "the leverage setting differs", None
        prices = {s: self.facts.quotes[s].last for s in [*self.books.symbols(), symbol]}
        changes = [(ledger.STRATEGIES.index(ticket.strategy), symbol, quantity)]
        for order in self.pending():  # as if everything unexplained were filled
            owner = self.journal.owners[order.id]
            if owner in ledger.STRATEGIES:
                rest = order.quantity - self.journal.filled(order.id)
                changes.append((ledger.STRATEGIES.index(owner), order.symbol, rest))
        held = [self.books.side[s].quantity for s in ledger.STRATEGIES]
        equity = self.equity or ZERO
        after = pieces.gross(held, prices, changes)
        if kind == pieces.EXIT_UP:  # this one does free the strategy's own holding
            after -= abs(quantity) * price
        if after > limits.exposure * equity:
            return "exposure", None
        nets = {**self.books.net, symbol: net + quantity}
        value = sum((abs(q) * prices[s] for s, q in nets.items()), ZERO)
        need = value / limits.leverage + limits.fee * (value + abs(quantity) * price)
        if need > min(equity, self.books.wallet()):
            return "margin", None  # the books keep a deposit from making room
        more = max(ZERO, abs(net + quantity) - abs(net)) * price / limits.leverage
        more += limits.fee * (value + abs(quantity) * price)
        if more > (self._available() or ZERO):
            return "available margin", None  # and the account shows what a withdrawal took
        if pieces.reduce_only(kind):
            return "", None
        old = self.facts.positions.get(symbol)
        entry = pieces.average_after(net, old.average if old and net else ZERO, quantity, price)
        side = net + quantity
        now = self.state.needed.get(symbol)
        if now is not None and self.state.moving.get(symbol) == now:
            stop = now  # it was moved for this addition; the price may not chase it again
        else:
            stop = pieces.stop_price(side, entry, limits.distance, contract.tick, now)
        if contract.mmr is None:
            return "the maintenance margin is unknown", None
        end = pieces.liquidation(side, entry, limits.leverage, contract.mmr)
        if (entry - end) * side <= 0 or not pieces.far_enough(
            side, entry, stop, end, limits.buffer
        ):
            return "the stop is too close to the liquidation price", None
        if pieces.passed(side, stop, price):
            return "the stop is already passed", None
        return "", stop

    def _available(self) -> Decimal | None:
        """What the account can really still use, never more than its wallet."""
        free = self.facts.available
        if free is None or not free.is_finite() or free < 0:
            return None
        return min(free, self.facts.wallet)

    def _stop_first(self, symbol: str, stop: Decimal) -> bool:
        """L19-1: an existing position gets the closer stop before the addition is sent."""
        state = self.state
        if not self.books.position(symbol) or stop == state.needed.get(symbol):
            return True
        if state.moving.get(symbol) != stop or self.now - state.moved.get(symbol, 0) >= ASK:
            state.moving[symbol], state.moved[symbol] = stop, self.now
            state.closest[symbol] = stop
            self.out.append(Ask(symbol))
            if symbol not in self.facts.unsure:
                self.out.append(SetStop(symbol, stop))
        return False

    def locked_until(self, symbol: str) -> int:
        """L20-4: neither strategy returns before the Monday after the event."""
        at = self.journal.last_event(symbol)
        return 0 if at is None else targets.lock_until(at)


def hour_ms(hour: int) -> int:
    return feeds.ORIGIN + hour * HOUR


def save(state: State) -> str:
    return json.dumps(dump(state), ensure_ascii=False, sort_keys=False)


def restore(text: str) -> State:
    state = load(json.loads(text))
    if not isinstance(state, State):
        raise rules.Hold("this is not a saved desk")
    return state
