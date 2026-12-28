"""The D121 live desk on invented prices and answers (M2-22e, PR 1). No network, keys or orders."""

import dataclasses
import json
import random
import socket
import sys
from decimal import Decimal as D
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
try:
    import d120_record as rec
    import d121_feed as feeds
    import d121_live as live
    import d121_live_books as ledger
    import d121_live_orders as pieces
    import d121_live_targets as targets
    import d121_rules as rules
    import d121_small as small
finally:
    sys.path.pop(0)

X, Y = "XUSDT", "YUSDT"
HOUR = feeds.HOUR_MS
MONDAY = 168 * 300  # the first live decision of these tests
SPEC = small.Spec(D("0.1"), D("0.1"), D(5), D(1000))


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def refuse(*_, **__):
        raise AssertionError("PR 1 must not open a connection")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(feeds, "download", refuse)


def limits(**change):
    """Values for tests only; none of them is an operating value."""
    values = dict(
        exposure=D(3),
        leverage=D(2),
        distance=D("0.2"),
        buffer=D("0.5"),
        daily=D("0.9"),
        daily_basis="initial",
        fall=D("0.9"),
        on_fall="keep",
        outage=None,
        shares=None,
        rest=None,
        fee=D("0.001"),
        quote_age=5000,
        tolerance=D("1e-9"),
    )
    return live.Limits(**{**values, **change})


class World:
    """A one-way account that fills market orders at the last price."""

    def __init__(self, price=100, fee="0", now=None, **change):
        self.limits = limits(**change)
        self.price = {X: D(str(price)), Y: D(str(price))}
        self.now = live.hour_ms(MONDAY + 1) + 60_000 if now is None else now
        self.position, self.average, self.stops = {}, {}, {}
        self.wallet, self.fee, self.seq, self.count = D(250), D(fee), 0, 0
        self.spec = SPEC
        self.contract = live.Contract(SPEC, D("0.01"), D("0.01"), (D(2), D(2)))
        self.contracts, self.more = {}, {}
        self.moves = True  # stop changes work
        self.fraction = D(1)  # of every order that fills
        state = live.State.begin(D(250), D("1e-9"), "abc", MONDAY, MONDAY, D(250))
        self.desk = live.Desk(self.limits, "d", "test", state, self.now - HOUR)
        self.desk.activate()
        self.signal = self.goal()
        self.sent, self.alerts = [], []

    @property
    def state(self):
        return self.desk.state

    def goal(self, r=None, d=None):
        """Targets of this hour. R keeps wanting what it holds unless `r` says otherwise."""
        hour = feeds.hour_of(self.now)
        if r is None:
            r = dict.fromkeys(self.desk.books.side["R"].quantity, 0.1)
        self.signal = targets.Targets(hour, targets.week_of(hour), r or {}, d or {}, "abc")
        return self.signal

    def facts(self, **more):
        positions, loss = {}, D(0)
        for s, q in self.position.items():
            mmr = self.contracts.get(s, self.contract).mmr or D("0.01")
            end = pieces.liquidation(q, self.average[s], self.limits.leverage, mmr)
            if self.limits.leverage == 1:  # a long without leverage has none
                end = self.average[s] * (D("0.001") if q > 0 else 2)
            positions[s] = pieces.Position(q, self.average[s], self.price[s], end)
            loss += q * (self.price[s] - self.average[s])
        held = self.position.items()
        used = sum((abs(q) * self.average[s] for s, q in held), D(0)) / self.limits.leverage
        quotes = {s: live.Quote(p, p, self.now) for s, p in self.price.items()}
        contracts = {s: self.contracts.get(s, self.contract) for s in self.price}
        values = dict(
            quotes=quotes,
            contracts=contracts,
            positions=positions,
            stops=tuple(self.stops.values()),
            wallet=self.wallet,
            unrealised=loss,
            deposits=D(0),
            complete=self.now,
            available=max(self.wallet - used, D(0)),
            identified=True,
        )
        return live.Facts(**{**values, **self.more, **more})

    def trade(self, order, symbol, quantity, price=None, tell=True, seq=None):
        """The exchange fills something."""
        price = self.price[symbol] if price is None else D(str(price))
        old, paid = self.position.get(symbol, D(0)), abs(quantity) * price * self.fee
        if old * quantity < 0:
            part = min(abs(old), abs(quantity)).copy_sign(old)
            self.wallet += part * (price - self.average[symbol])
        self.wallet -= paid
        ledger.move(self.position, self.average, symbol, old, quantity, price)
        self.seq += 1
        self.count += 1
        number = self.seq if seq is None else seq
        fill = ledger.Fill(f"x{self.count}", number, self.now, symbol, order, quantity, price, paid)
        stop = self.stops.get(symbol)
        if symbol not in self.position:
            self.stops.pop(symbol, None)
        elif stop:
            self.stops[symbol] = dataclasses.replace(stop, quantity=-self.position[symbol])
        if tell:
            self.desk.record(fill, self.now)
        return fill

    def protect(self, symbol, price):
        self.count += 1
        stop = pieces.Stop(
            f"s{self.count}", symbol, -self.position[symbol], price, "StopLoss", "Full",
            "LastPrice", self.position[symbol] < 0, True,
        )  # fmt: skip
        self.stops[symbol] = stop

    def carry_out(self, actions):
        for a in actions:
            if isinstance(a, live.Send):
                self.sent.append(a)
                net = self.position.get(a.symbol, D(0))
                done = self.spec.down(a.quantity * self.fraction)
                if a.reduce_only:
                    done = min(abs(done), abs(net)).copy_sign(done) if net * done < 0 else D(0)
                if done:
                    self.trade(a.id, a.symbol, done)
                    if a.stop is not None and a.symbol in self.position:
                        self.protect(a.symbol, a.stop)
                self.desk.finish(a.id, done)
            elif isinstance(a, live.SetStop) and self.moves and a.symbol in self.position:
                self.protect(a.symbol, a.price)
            elif isinstance(a, live.Alert):
                self.alerts.append(a)

    def look(self, **more):
        return self.desk.step(self.now, self.facts(**more), self.signal)

    def run(self, steps=12, every=1000):
        first = len(self.sent)
        for _ in range(steps):
            self.carry_out(self.look())
            self.now += every
        return self.sent[first:]

    def later(self, hours=1, minute=1):
        """The next hour, one minute in."""
        self.now = live.hour_ms(feeds.hour_of(self.now) + hours) + minute * 60_000

    def hold(self, r=0, d=0, symbol=X):
        """Start with holdings that were really bought, and a stop below or above them."""
        for name, quantity in (("R", D(str(r))), ("D", D(str(d)))):
            if quantity:
                order = f"set-{name}-{symbol}-{self.count}"
                self.desk.journal.own(order, name)
                self.trade(order, symbol, quantity)
        self.desk.journal.steps[symbol] = SPEC.step
        if symbol in self.position:
            side = D(80) if self.position[symbol] > 0 else D(120)
            self.protect(symbol, side * self.price[symbol] / 100)
        self.state.watch.clear()
        week = targets.week_of(feeds.hour_of(self.now))
        self.state.adjusted = dict.fromkeys([X, Y], week)
        self.goal()
        return self

    def held(self, symbol=X):
        return tuple(self.desk.books.held(s, symbol) for s in "RD")

    def restart(self, now=None):
        text = live.save(self.state)
        state = live.restore(text)
        assert live.save(state) == text
        self.desk = live.Desk(self.limits, "d", "test", state, self.now if now is None else now)


def weight(quantity, price=100, equity=125):
    return (abs(quantity) + 0.05) * price / equity * (1 if quantity >= 0 else -1)


# --- pieces (L5, L6) ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "r, d, who, change, expected",
    [
        (10, -8, "D", 8, [(8, pieces.EXIT_UP)]),
        (10, -10, "D", 4, [(4, pieces.EXIT_UP)]),
        (10, -8, "D", -1, [(-1, pieces.ADD_DOWN)]),
        (10, 3, "D", -5, [(-3, pieces.SAFE), (-2, pieces.ADD_DOWN)]),
        (10, -8, "R", -10, [(-2, pieces.SAFE), (-8, pieces.EXIT_UP)]),
        (2, -5, "R", -4, [(-2, pieces.EXIT_UP), (-2, pieces.ADD)]),
    ],
)
def test_the_six_examples_of_the_list(r, d, who, change, expected):
    held, net, out = D(r if who == "R" else d), D(r + d), []
    for piece in pieces.split(held, net, D(change)):
        out.append((piece, pieces.classify(held, net, piece)))
        held, net = held + piece, net + piece
    assert out == expected
    assert [pieces.reduce_only(k) for _, k in out] == [
        k in (pieces.SAFE, pieces.ADD_DOWN) for _, k in expected
    ]


def test_no_piece_passes_a_zero_and_all_of_them_make_the_order():
    numbers = range(-12, 13)
    for held in numbers:
        for net in numbers:
            for change in numbers:
                cut = pieces.split(D(held), D(net), D(change))
                assert sum(cut) == change and len(cut) <= 3 and all(cut)
                s, n = D(held), D(net)
                for i, piece in enumerate(cut):
                    kind = pieces.classify(s, n, piece)  # refuses a crossing
                    after = abs(s + piece) < abs(s), abs(n + piece) < abs(n)
                    assert (kind == pieces.SAFE) == all(after)
                    assert kind != pieces.SAFE or i == 0  # safe pieces come first
                    s, n = s + piece, n + piece


def test_order_ids_are_short_and_different():
    longest = "10000000AIDOGEUSDT"
    names = {pieces.order_id("l", w, 99999, i, longest) for w in "RDA" for i in range(100)}
    assert len(names) == 300 and max(map(len, names)) <= 36
    with pytest.raises(rules.Hold):
        pieces.order_id("d", "R", 1, 0, "A" * 40)


def test_a_turn_goes_in_pieces_one_after_another():
    w = World().hold(r="0.5", d="0.3")
    w.goal(d={X: weight(-0.2)})
    sent = w.run()
    assert [(a.quantity, a.reduce_only, a.stop) for a in sent] == [
        (D("-0.3"), True, None),
        (D("-0.2"), True, None),
    ]
    assert [a.id for a in sent] == [f"dD-{MONDAY + 1}-{i}-{X}" for i in (0, 1)]
    assert w.held() == (D("0.5"), D("-0.2")) and w.position[X] == D("0.3")


def test_the_second_piece_opens_only_after_the_position_is_really_zero():
    w = World().hold(r="0.5", d="-0.3")
    w.state.adjusted.clear()
    w.goal(r={}, d={X: weight(-0.3)})
    [first] = [a for a in w.look() if isinstance(a, live.Send)]
    assert first.quantity == D("-0.2") and first.reduce_only
    assert not [a for a in w.look() if isinstance(a, live.Send)]  # still open
    w.trade(first.id, X, first.quantity)
    old = w.facts(positions={X: pieces.Position(D("0.2"), D(100), D(100))})
    w.desk.finish(first.id, first.quantity)
    assert not [a for a in w.desk.step(w.now, old, w.signal) if isinstance(a, live.Send)]
    [second] = [a for a in w.look() if isinstance(a, live.Send)]
    assert second.quantity == D("-0.3") and not second.reduce_only and second.stop == D(120)


@pytest.mark.parametrize("why", ["partial", "refused", "lost", "window", "paused", "small"])
def test_the_later_piece_is_not_sent_when_something_is_wrong(why):
    w = World(price=10 if why == "small" else 100).hold(r="0.5", d="-0.3")
    w.state.adjusted.clear()
    goal = {X: weight(-0.3, price=10)} if why == "small" else {X: weight(-0.3)}
    w.goal(r={}, d=goal)
    [first] = [a for a in w.look() if isinstance(a, live.Send)]
    assert first.quantity == D("-0.2")
    done = {"partial": D("-0.1"), "refused": D(0)}.get(why, first.quantity)
    if why == "lost":
        w.desk.lose(first.id)
    else:
        if done:
            w.trade(first.id, X, done)
        w.desk.finish(first.id, done)
    if why == "window":
        w.now = live.hour_ms(MONDAY + 1) + live.WINDOW
    w.state.paused = why == "paused"
    assert not w.run()
    assert w.held()[0] == D("0.5") + (D(0) if why == "lost" else done)  # as it really is
    if done != first.quantity:
        assert w.state.skipped[-1][-1] == "the piece before was not filled"


def test_one_order_is_out_at_a_time():
    w = World()
    w.goal(d={X: 0.5, Y: 0.5})
    [first] = sends(w.look())
    assert not sends(w.look())
    w.carry_out([first])
    [second] = sends(w.look())
    assert {first.symbol, second.symbol} == {X, Y}


def test_an_order_without_an_answer_stops_new_risk_everywhere():
    w = World()
    w.goal(d={X: 0.5, Y: 0.5})
    [first] = sends(w.look())
    w.desk.lose(first.id)
    assert not w.run() and w.desk.halts("D") == ["an order has no answer"]
    w.desk.finish(first.id, D(0))  # found out: it never traded
    [second] = w.run()
    assert second.symbol != first.symbol


def test_the_window_ends_exactly_after_ten_minutes():
    for late, count in ((live.WINDOW - 1, 1), (live.WINDOW, 0)):
        w = World(now=live.hour_ms(MONDAY + 1) + late)
        w.goal(d={X: 0.5})
        assert len([a for a in w.look() if isinstance(a, live.Send)]) == count


def test_a_reduce_only_addition_still_needs_five_dollars():
    w = World(price=10).hold(r=5)
    w.goal(d={X: weight(-0.4, price=10)})
    assert not w.run() and w.state.skipped[-1][-1] == "notional"
    w = World(price=10).hold(r=5, d="0.4")
    assert [a.quantity for a in w.run()] == [D("-0.4")]  # 4 USDT, but safe


@pytest.mark.parametrize("why", ["paused", "locked", "window", "exposure", "fallen", "started"])
def test_only_safe_reductions_leave_while_new_risk_is_stopped(why):
    def stop(w):
        w.state.paused = why == "paused"
        w.state.fallen = why == "fallen"
        w.state.activation = "" if why == "locked" else "test"
        if why == "window":
            w.now = live.hour_ms(MONDAY + 1) + live.WINDOW
        if why == "exposure":
            w.desk.limits = limits(exposure=D("0.1"))
        if why == "started":
            w.restart()
        w.goal()

    w = World().hold(r="0.5", d="-0.3")  # closing D would raise the position
    stop(w)
    assert not w.run() and w.held() == (D("0.5"), D("-0.3"))
    w = World().hold(r="0.5", d="0.3")
    stop(w)
    [order] = w.run()
    assert order.quantity == D("-0.3") and order.reduce_only


def test_opposite_holdings_without_a_position_wait_until_new_risk_is_allowed():
    w = World().hold(r="0.8", d="-0.8")
    w.state.paused = True
    w.goal()
    assert not w.run() and w.held() == (D("0.8"), D("-0.8"))
    assert not [a for a in w.alerts if a.urgent]


def half_done():
    """D turns from +1 to short: the first piece is out, the second still to come."""
    w = World().hold(d=1)
    w.goal(d={X: -0.4})
    [first] = sends(w.look())
    assert first.quantity == -1 and first.reduce_only
    return w, first


@pytest.mark.parametrize("why", ["nothing", "lost", "missing", "unread", "stream", "unproven"])
def test_a_stop_between_two_pieces_ends_the_rest_even_when_it_is_over(why):
    w, first = half_done()
    signal = w.signal
    if why == "lost":
        w.desk.lose(first.id)  # found again before anybody looked
    w.trade(first.id, X, first.quantity)
    w.desk.finish(first.id, first.quantity)
    if why == "missing":
        w.signal = targets.Missing("stopped")
        w.look()
        w.signal = signal
    elif why == "unread":
        w.look(answered=False)
    elif why == "stream":
        w.look(stream=False)
    elif why == "unproven":
        w.state.watch[Y] = live.Watch(w.now)
        w.desk.journal.own("y", "R")
        w.trade("y", Y, D(1))
        w.look()
        w.protect(Y, D(80))
    if why == "nothing":
        [second] = w.run()
        assert second.quantity == D("-0.5") and not second.reduce_only
        return
    w.restart(w.now - HOUR)  # stays that way
    w.goal(r={Y: 0.1} if why == "unproven" else {}, d={X: -0.4})
    assert not [a for a in w.run() if a.symbol == X] and w.held() == (0, 0)
    w.later()
    w.goal(r={Y: 0.1} if why == "unproven" else {}, d={X: -0.4})
    assert [a.quantity for a in w.run() if a.symbol == X] == [D("-0.5")]  # a new decision


def test_a_stop_while_the_first_piece_is_out_ends_the_rest_too():
    w, first = half_done()
    w.look(stream=False)
    w.carry_out([first])
    assert not w.run() and w.state.skipped[-1][-1] == "the private stream is down"


# --- limits (L7) ----------------------------------------------------------------------------


def test_exposure_counts_both_strategies_and_an_equal_value_passes():
    for limit, count in ((D("0.8"), 1), (D("0.799"), 0)):
        w = World(exposure=limit).hold(r=1)
        w.goal(d={X: -0.8})  # 100 USDT against 100 held: net 0, together 200 of 250
        assert len(w.run()) == count
        assert count or w.state.skipped[-1][-1] == "exposure"


def test_an_unexplained_order_is_counted_as_if_it_filled():
    price, held = {X: D(100)}, [{X: D(1)}, {X: D(-1)}]
    assert pieces.gross(held, price, []) == 200
    assert pieces.gross(held, price, [(0, X, D(1))]) == 300
    assert pieces.gross(held, price, [(0, X, D(-1))]) == 200  # a reduction earns nothing yet
    assert pieces.gross(held, price, [(1, X, D(3))]) == 300  # turned to +2


@pytest.mark.parametrize(
    "change, reason",
    [
        (dict(leverage=(D(2), D(3))), "the leverage setting differs"),
        (dict(leverage=None), "the leverage setting differs"),
        (dict(mmr=None), "the maintenance margin is unknown"),
        (dict(mmr=D("0.11")), "the stop is too close to the liquidation price"),
        (dict(trading=False), "not trading"),
        (dict(ends=10**14), "the contract is ending"),
    ],
)
def test_contract_conditions_of_new_risk(change, reason):
    w = World()
    w.contracts[X] = dataclasses.replace(w.contract, **change)
    w.goal(d={X: 0.5})
    assert not w.run() and w.state.skipped[-1][-1] == reason


def test_twenty_percent_is_only_allowed_up_to_ten_percent_maintenance_margin():
    for mmr, fits in ((D("0.10"), True), (D("0.1001"), False)):
        end = pieces.liquidation(D(1), D(100), D(2), mmr)
        assert pieces.far_enough(D(1), D(100), D(80), end, D("0.5")) is fits
        end = pieces.liquidation(D(-1), D(100), D(2), mmr)
        assert pieces.far_enough(D(-1), D(100), D(120), end, D("0.5")) is fits


@pytest.mark.parametrize("fee, count", [("0.03", 1), ("0.041", 0)])
def test_margin_is_checked_with_the_fee(fee, count):
    w = World(exposure=D(9))
    w.desk.limits = limits(exposure=D(9), fee=D(fee))
    w.goal(d={X: 3.47})  # 430 USDT needs 215 margin, and the fee on 860 is kept aside
    assert len(w.run()) == count
    assert count or w.state.skipped[-1][-1] == "margin"


def test_a_withdrawal_leaves_no_room_for_new_risk_but_for_reductions():
    w = World()
    w.wallet -= 249
    w.more = dict(deposits=D(-249))
    w.goal(d={X: 0.5})
    assert not w.run() and not w.desk.trouble
    assert w.state.skipped[-1][-1] == "available margin"
    w.later()
    w.goal(d={X: 0.5})
    w.more = dict(deposits=D(-249), available=D(250))  # it cannot be more than the wallet
    assert not w.run()
    w = World().hold(d=1)
    w.wallet -= 199
    w.more = dict(deposits=D(-199), available=D(0))
    w.goal()
    assert [a.quantity for a in w.run()] == [-1]


@pytest.mark.parametrize("free", [None, D(-1), D("NaN")])
def test_an_unknown_available_margin_stops_new_risk_only(free):
    w = World().hold(d=1)
    w.more = dict(available=free)
    w.goal(d={X: weight(1), Y: 0.5})
    assert not w.run() and w.desk.halts("D") == ["the available margin is unknown"]
    w.later()
    w.goal()
    assert [a.quantity for a in w.run()] == [-1]


def test_the_available_margin_is_enough_at_exactly_the_needed_value():
    for free, count in ((D("30.12"), 1), (D("30.11"), 0)):  # 60 / 2 and twice 0.1 % of 60
        w = World()
        w.more = dict(available=free)
        w.goal(d={X: 0.5})
        assert len(w.run()) == count


def test_a_deposit_does_not_make_the_orders_larger():
    sizes = []
    for extra in (0, 1000):
        w = World(exposure=D(9))
        w.wallet += extra
        w.more = dict(deposits=D(extra))
        w.goal(d={X: 0.5})
        sizes.append([a.quantity for a in w.run()])
        w.later()
        w.goal(d={X: 5})  # 625 USDT, more than twice the 250 of the books
        assert not w.run() and w.state.skipped[-1][-1] == "margin"
    assert sizes[0] == sizes[1] == [D("0.6")]


@pytest.mark.parametrize("shares", [("0.6", "0.6"), ("0.5", "0.4"), ("-0.5", "1.5")])
def test_the_shares_of_the_daily_limit_make_a_whole(shares):
    with pytest.raises(rules.Hold):
        limits(shares=dict(zip("RD", map(D, shares), strict=True)))


# --- stops (L18, L19) -----------------------------------------------------------------------


def test_stop_prices_are_rounded_toward_the_entry_and_never_loosened():
    tick = D("0.5")
    assert pieces.stop_price(D(1), D("100.3"), D("0.2"), tick) == D("80.5")  # 80.24
    assert pieces.stop_price(D(-1), D("100.3"), D("0.2"), tick) == D("120")  # 120.36
    assert pieces.stop_price(D(1), D(90), D("0.2"), tick, D(80)) == D(80)
    assert pieces.stop_price(D(-1), D(110), D("0.2"), tick, D(120)) == D(120)


def test_a_closer_stop_is_moved_and_confirmed_before_the_addition():
    w = World().hold(r=1)
    w.price[X] = D(140)
    w.goal(d={X: weight(0.5, 140)})
    actions = w.look()
    [move] = [a for a in actions if isinstance(a, live.SetStop)]
    assert move.price == pieces.stop_price(D(1), D(170) / D("1.5"), D("0.2"), D("0.01"))
    assert not [a for a in actions if isinstance(a, live.Send)]
    w.now += 1000
    assert not [a for a in w.look() if isinstance(a, live.Send)]  # not confirmed yet
    w.protect(X, move.price)
    w.price[X] = D("140.5")  # the price may not chase the stop again
    [order] = [a for a in w.look() if isinstance(a, live.Send)]
    assert order.stop == move.price and order.quantity == D("0.5")


def test_an_addition_below_the_entry_keeps_the_old_stop():
    w = World().hold(r=1)
    w.price[X] = D(90)
    w.goal(d={X: weight(0.5, 90)})
    [order] = w.run()
    assert order.stop == D(80) and w.stops[X].price == D(80)


@pytest.mark.parametrize(
    "change",
    [
        dict(kind=None),
        dict(kind="PartialStopLoss"),
        dict(mode="Partial"),
        dict(mode=None),
        dict(trigger="MarkPrice"),
        dict(active=False),
        dict(quantity=D(-2)),  # the position grew from 2 to 5
        dict(quantity=None),
        dict(quantity=D(5)),
        dict(price=None),
        dict(price=D("79.99")),
        dict(price=D("NaN")),
        dict(rises=None),
        dict(rises=True),
    ],
)
def test_only_a_proven_full_stop_protects(change):
    position = pieces.Position(D(5), D(100), D(100))
    stop = pieces.Stop("s", X, D(-5), D(80), "StopLoss", "Full", "LastPrice", False, True)
    assert pieces.covers(stop, position, D(80))
    assert not pieces.covers(dataclasses.replace(stop, **change), position, D(80))


def test_a_stop_without_a_price_does_not_protect_a_short():
    position = pieces.Position(D(-5), D(100), D(100))
    stop = pieces.Stop("s", X, D(5), D(120), "StopLoss", "Full", "LastPrice", True, True)
    assert pieces.covers(stop, position, D(120))
    for price in (D(0), D(-1)):
        assert not pieces.covers(dataclasses.replace(stop, price=price), position, D(120))


def unprotected(quantity=1):
    w = World().hold(r=quantity)
    w.stops.clear()
    w.moves = False
    w.goal()
    w.zero = w.now
    return w


def sends(actions):
    return [a for a in actions if isinstance(a, live.Send)]


def urgent(actions):
    return [a.quantity for a in sends(actions) if a.id.startswith("dA-")]


def test_the_clock_of_an_unprotected_position():
    w = unprotected()
    w.goal(d={Y: 0.5})
    first = w.look()
    assert [a.urgent for a in first if isinstance(a, live.Alert)] == [True]  # at once
    assert [a for a in first if isinstance(a, live.Ask)] and not sends(first)  # Y is blocked too
    w.now = w.zero + 4999
    assert not [a for a in w.look() if isinstance(a, live.Ask)]
    w.now = w.zero + 5000
    assert {type(a) for a in w.look()} == {live.Ask, live.SetStop}
    w.now = w.zero + 29_999
    assert not sends(w.look())
    w.now = w.zero + 30_000
    [order] = sends(w.look())
    assert order.quantity == -1 and order.reduce_only and order.id.startswith("dA-")
    w.desk.lose(order.id)
    w.now = w.zero + 59_999
    assert not [a for a in w.look() if isinstance(a, live.Alert) and "60 s" in a.text]
    w.now = w.zero + 60_000
    out = w.look()
    assert [a for a in out if isinstance(a, live.Alert) and "60 s" in a.text]
    assert not sends(out)  # the lost one has to be explained first
    w.now += 5000
    out = w.look()
    assert [a for a in out if isinstance(a, live.Ask)]  # looking goes on every 5 s
    assert not [a for a in out if isinstance(a, live.Alert) and X in a.text]


def changes(actions):
    return [a.price for a in actions if isinstance(a, live.SetStop)]


def test_a_better_entry_price_does_not_loosen_the_attached_stop():
    w = World()
    w.goal(d={X: 0.5})
    [order] = sends(w.look())
    assert order.stop == 80
    w.trade(order.id, X, order.quantity, price=99)
    w.desk.finish(order.id, order.quantity)
    w.restart(w.now - HOUR)
    w.price[X] = D(99)
    out = w.look()  # the stop is not shown
    assert changes(out) == [D(80)]  # not 79.20
    assert X in w.state.watch  # having asked for it proves nothing
    w.protect(X, D("79.2"))
    w.look()
    assert X in w.state.watch
    w.protect(X, D(80))
    w.look()
    assert X not in w.state.watch


def test_a_worse_entry_price_brings_the_stop_closer():
    w = World()
    w.goal(d={X: -0.5})
    [order] = sends(w.look())
    w.trade(order.id, X, order.quantity, price=99)
    w.desk.finish(order.id, order.quantity)
    assert order.stop == 120 and changes(w.look()) == [D("118.8")]


def test_a_repair_is_not_looser_than_a_closer_stop_that_was_asked_for():
    w = World().hold(r=1)
    w.price[X] = D(140)
    w.goal(d={X: weight(0.5, 140)})
    [closer] = changes(w.look())
    w.stops.clear()  # whatever became of it
    w.now += 5000
    assert closer > 80 and changes(w.look()) == [closer]
    w.now += 5000
    w.price[X] = D(90)  # below it: only the one that is needed can still be set
    assert changes(w.look()) == [D(80)]


@pytest.mark.parametrize(
    "quantity, price", [(-1, 0), (-1, "-5"), (-1, 99), (-1, 100), (1, 101), (1, 100)]
)
def test_a_stop_that_cannot_be_true_protects_nothing(quantity, price):
    w = World().hold(r=quantity)
    w.protect(X, D(price))
    w.moves = False
    w.goal(d={Y: 0.5})
    start, out = w.now, w.look()
    assert not sends(out) and X in w.state.watch
    assert [a for a in out if isinstance(a, live.Ask)]
    assert all(80 <= p <= 120 for p in changes(out))
    w.now = start + 29_999
    assert not sends(w.look())
    w.now = start + 30_000
    assert urgent(w.look()) == [-quantity]


def test_a_stop_that_is_firing_is_neither_changed_nor_overtaken():
    w = World().hold(r=1)
    w.goal()
    w.look()
    w.price[X] = D("79.9")
    out = w.look()
    assert not sends(out) and not changes(out) and X in w.state.watch
    w.trade(w.stops[X].id, X, D(-1))
    w.look()
    assert w.held() == (0, 0) and len(w.desk.journal.stops()) == 1


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize(
    "gaps", [(29_000,), (1000,), (5000, 10_000, 15_000, 20_000, 25_000, 29_999)]
)
@pytest.mark.parametrize("missing", ["gone", "old", "zero"])
def test_a_missing_price_does_not_settle_a_doubt_about_the_stop(gaps, missing, restart):
    w = World().hold(r=1)
    w.goal()
    w.price[X] = D("79.9")
    start = w.now
    assert not sends(w.look()) and X in w.state.watch
    for gap in gaps:
        w.now = start + gap
        if restart:
            w.restart()
        last, at = (D(0), w.now) if missing == "zero" else (D("79.9"), w.now - 5001)
        quotes = {} if missing == "gone" else {X: live.Quote(last, last, at)}
        out = w.look(quotes=quotes)
        assert not sends(out) and not changes(out) and w.state.watch[X].since == start
    w.now = start + 29_999
    assert not sends(w.look())
    w.now = start + 30_000
    assert urgent(w.look()) == [-1]


def test_the_reduction_comes_even_when_the_price_is_still_missing():
    w = World().hold(r=1)
    w.goal()
    w.price[X] = D("79.9")
    w.look()
    w.now += 30_000
    assert urgent(w.look(quotes={})) == [-1]


@pytest.mark.parametrize("restart", [False, True])
def test_a_stop_that_fired_without_a_price_needs_no_reduction(restart):
    w = World().hold(r=1)
    w.goal()
    w.price[X] = D("79.9")
    w.look()
    stop = w.stops[X].id
    w.now += 29_000
    w.look(quotes={})
    if restart:
        w.restart()
    w.trade(stop, X, D(-1))
    w.now += 1000
    assert not sends(w.look()) and w.held() == (0, 0) and not w.state.watch
    assert len(w.desk.journal.stops()) == 1


def test_a_newer_price_on_the_right_side_settles_the_doubt():
    w = World().hold(r=1)
    w.goal()
    w.price[X] = D("79.9")
    w.look()
    w.now += 10_000
    w.look(quotes={})
    w.price[X] = D(81)
    w.look()
    assert not w.state.watch
    w.now += 1000
    w.look(quotes={})  # a missing price alone does not start a new doubt
    assert not w.state.watch


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("behind", [0, 1, 1000])
def test_a_price_that_is_not_later_does_not_settle_the_doubt(behind, restart):
    """Prices may arrive out of order: one from before the doubt says nothing about it."""
    w = World().hold(r=1)
    w.goal()
    w.price[X] = D("79.9")
    start = w.now
    w.look()
    w.now = start + 1000
    if restart:
        w.restart()
    out = w.look(quotes={X: live.Quote(D(81), D(81), start - behind)})
    assert not sends(out) and not changes(out) and w.state.watch[X].since == start
    if restart:
        w.restart()
    w.now = start + 29_999
    assert not sends(w.look())
    w.now = start + 30_000
    assert urgent(w.look()) == [-1]


@pytest.mark.parametrize("restart", [False, True])
def test_only_a_price_later_than_the_last_one_beyond_the_stop_settles_the_doubt(restart):
    w = World().hold(r=1)
    w.goal()
    start = w.now

    def see(price, at, now):
        w.now = start + now
        if restart:
            w.restart()
        return w.look(quotes={X: live.Quote(D(price), D(price), start + at)})

    see("79.9", 0, 0)
    see("79.8", 2000, 2000)  # still beyond: the newest time moves on, the clock does not
    see("79.9", 1000, 2500)  # a late older one does not take it back
    for at in (1500, 1999, 2000):
        assert not sends(see(81, at, 3000))
        assert w.state.watch[X].since == start and w.state.watch[X].beyond == start + 2000
    see(81, 2001, 3000)
    assert not w.state.watch
    w.now = start + 30_000
    assert not sends(w.look(quotes={X: live.Quote(D(81), D(81), w.now)})) and w.held() == (1, 0)


def test_the_reduction_comes_when_only_earlier_prices_arrive():
    w = World().hold(r=1)
    w.goal()
    w.price[X] = D("79.9")
    start = w.now
    w.look()
    w.now = start + 29_000
    w.look()
    w.now = start + 30_000
    assert urgent(w.look(quotes={X: live.Quote(D(81), D(81), start + 28_999)})) == [-1]


@pytest.mark.parametrize("price, wait", [(70, 0), (100, 30_000)])
def test_a_reduction_and_a_stop_change_never_leave_together(price, wait):
    w = unprotected()
    w.price[X] = D(price)
    if wait:
        w.look()
        w.now += wait
    out = w.look()
    assert urgent(out) == [-1] and not changes(out)
    kinds = [type(a) for a in out if not isinstance(a, live.Alert)]
    assert kinds == [live.Ask, live.Send]


def test_the_stop_is_set_again_only_for_what_the_reduction_left():
    w = unprotected(2)
    w.look()
    w.now += 30_000
    [order] = sends(w.look())
    w.now += 1000
    w.trade(order.id, X, D(-1))
    assert not changes(w.look())  # not over yet
    w.desk.finish(order.id, D(-1))
    out = w.look()
    assert changes(out) == [D(80)] and not sends(out)
    w.now += 4000  # still not proven: the rest goes too, without a stop change beside it
    out = w.look()
    assert urgent(out) == [-1] and not changes(out)


def test_after_a_slow_reduction_the_rest_is_reduced_too():
    w = unprotected(2)
    w.price[X] = D(79)
    [order] = sends(w.look())  # at once, the needed stop is already passed
    w.price[X] = D(100)
    w.trade(order.id, X, D(-1))
    w.now += 5000
    out = w.look()
    assert [a for a in out if isinstance(a, live.Ask)] and not (changes(out) or sends(out))
    w.now += 1000
    w.desk.finish(order.id, D(-1))
    out = w.look()  # begun once, an emergency is brought to its end (L20-5)
    assert urgent(out) == [-1] and not changes(out)


def test_a_clean_up_of_an_unprotected_position_sends_no_stop_change():
    w = unprotected()
    w.desk.clean([X], "test")
    out = w.look()
    assert urgent(out) == [-1] and not changes(out)


def test_an_account_that_may_be_another_one_is_never_traded():
    w = World().hold(r=1)
    w.more = dict(identified=False)
    w.stops.clear()
    w.goal(r={})
    w.run(steps=40, every=5000)
    assert not w.sent and any(a.urgent for a in w.alerts)


def test_an_estimate_needs_a_known_contract_and_a_quantity():
    w = World().hold(r=1)
    w.more = dict(answered=False, contracts={})
    assert not w.run(steps=40, every=5000)
    w = World().hold(r="0.8", d="-0.8")
    w.more = dict(answered=False)
    assert not w.run(steps=40, every=5000)


def test_neither_a_restart_nor_another_fill_gives_more_time():
    w = unprotected(2)
    w.look()
    w.now = w.zero + 20_000
    w.restart()
    w.look()
    w.desk.journal.own("more", "D")
    w.trade("more", X, D(1))
    w.stops.clear()
    w.now = w.zero + 29_999
    assert not sends(w.look())
    w.now = w.zero + 30_000
    assert urgent(w.look()) == [D(-3)]


def test_a_fill_found_after_a_restart_counts_from_the_exchange_time():
    w = World()
    w.desk.journal.own("a", "R")
    fill = w.trade("a", X, D(1), tell=False)
    w.now += 45_000
    w.restart()
    w.desk.record(fill, w.now)
    w.goal(r={X: weight(1)})
    assert urgent(w.look()) == [D(-1)]  # looked once, then out


def test_an_old_smaller_stop_does_not_stop_the_emergency():
    w = World().hold(r=2)
    old = w.stops[X]
    w.desk.journal.own("more", "D")
    w.trade("more", X, D(3))
    w.stops[X], w.moves = old, False
    w.goal(d={X: weight(3)})
    start = w.now
    w.look()
    w.now = start + 30_000
    assert urgent(w.look()) == [D(-5)]


def test_an_unanswered_stop_change_is_looked_up_before_it_is_repeated():
    w = unprotected()
    out = w.look(unsure=frozenset({X}))
    assert [a for a in out if isinstance(a, live.Ask)]
    assert not [a for a in out if isinstance(a, live.SetStop)]


def test_a_position_the_account_cannot_show_is_treated_as_unprotected():
    w = World().hold(r=1)
    start = w.now
    assert not sends(w.look(answered=False))
    w.now = start + 30_000
    assert urgent(w.look(answered=False)) == [D(-1)]


def test_a_position_closed_by_hand_is_not_sold_again():
    w = World().hold(r=1)
    w.position.clear(), w.average.clear(), w.stops.clear()
    w.run(steps=40, every=5000)
    assert not w.sent and w.held() == (1, 0)
    assert any("different quantities" in a.text for a in w.alerts)


def test_a_real_liquidation_price_moves_the_stop_or_ends_the_position():
    w = World().hold(r=1)
    near = {X: pieces.Position(D(1), D(100), D(100), D(70))}
    [move] = [a for a in w.look(positions=near) if isinstance(a, live.SetStop)]
    assert move.price == D(85)
    w = World().hold(r=1)
    w.price[X] = D(84)
    near = {X: pieces.Position(D(1), D(100), D(84), D(70))}
    assert urgent(w.look(positions=near, unrealised=D(-16))) == [D(-1)]


# --- account events (L20) -------------------------------------------------------------------


def book(r=0, d=0, price=100, step="0.1"):
    j = ledger.Journal(D(250), D("1e-9"), steps={X: D(step)})
    for i, (name, q) in enumerate((("R", D(str(r))), ("D", D(str(d))))):
        j.own(name.lower(), name)
        if q:
            j.add_fill(ledger.Fill(f"{name}0", i - 1, 0, X, name.lower(), q, D(price), D(0)))
    return j


def put(j, seq, order, quantity, price=80, fee="0", at=None, name=None):
    j.add_fill(
        ledger.Fill(
            name or f"f{seq}{order}", seq, at or 1000 + seq, X, order, D(str(quantity)),
            D(str(price)), D(fee),
        )
    )  # fmt: skip


def stop_event(j, kind=ledger.STOP, order="stop"):
    event = j.begin(X, kind)
    j.own(order, event.id, kind)
    return event


def test_a_full_stop_settles_the_part_that_cancelled_out():
    j = book(10, -8)
    before = j.books()
    event = stop_event(j)
    put(j, 5, "stop", -2, fee="0.1")
    mid = j.books()
    assert mid.held("R", X) == 10 and mid.position(X) == 0  # not shared out yet
    assert mid.held(ledger.LOOSE, X) == -2
    j.close(event)
    now = j.books()
    cash = {s: now.side[s].cash - before.side[s].cash for s in "RD"}
    assert cash == {"R": D("799.9"), "D": D(-640)} and not now.symbols()
    assert now.wallet() - before.wallet() == D("-40.1")  # the wallet, not the sales value
    assert now.side["D"].fees == 0


def test_a_part_of_a_stop_leaves_both_holdings():
    j = book(10, -8)
    event = stop_event(j)
    put(j, 5, "stop", -1)
    j.close(event)
    assert (j.books().held("R", X), j.books().held("D", X)) == (9, -8)


def test_the_exchange_order_counts_and_not_the_order_of_the_messages():
    j = book(2, 1)
    event = stop_event(j)
    put(j, 6, "stop", -2)
    put(j, 5, "d", -1, price=81)
    j.close(event)
    assert not j.books().symbols()
    j = book(2, 1)
    event = stop_event(j)
    put(j, 6, "stop", -2)
    put(j, 6, "d", -1, price=81)
    with pytest.raises(rules.Hold, match="order of the fills"):
        j.close(event)
    assert event.closed is None and j.books().held("R", X) == 2


def test_a_strategy_fill_between_two_stop_fills_changes_the_shares():
    j = book(1, 1)
    event = stop_event(j)
    put(j, 5, "stop", -1)
    put(j, 6, "d", "-0.5")
    put(j, 7, "stop", "-0.5", price=70)
    j.close(event)
    now = j.books()
    assert not now.symbols()
    assert now.side["R"].cash == 125 - 100 + 40 + 35  # the last part was all R's


def test_random_events_do_not_depend_on_the_messages_and_always_add_up():
    rng = random.Random(5)
    for _ in range(1500):
        r, d = rng.randint(-30, 30) / 10, rng.randint(-30, 30) / 10
        net, fills = D(str(r)) + D(str(d)), []
        for seq in range(1, rng.randint(2, 6)):
            price, fee = rng.randint(50, 99), str(rng.randint(0, 9) / 100)
            if net and rng.random() < 0.6:
                size = D(rng.randint(1, int(abs(net) * 10))) / 10
                change, order = size.copy_sign(-net), "stop"
            else:
                change, order = D(rng.choice([-1, 1]) * rng.randint(1, 9)) / 10, rng.choice("rd")
            fills.append((seq, order, change, price, fee))
            net += change
        results = []
        for mixed in (False, True):
            j = book(r, d)
            event = stop_event(j)
            start = j.books()
            rows = rng.sample(fills, len(fills)) + [rng.choice(fills)] if mixed else fills
            for seq, order, change, price, fee in rows:
                put(j, seq, order, change, price, fee)
                now = j.books()
                assert sum(now.held(s, X) for s in ("R", "D", "?")) == now.position(X)
            j.close(event)
            now = j.books()
            assert now.position(X) == net == now.held("R", X) + now.held("D", X)
            money = sum(b.cash for b in now.side.values()) - sum(
                b.cash for b in start.side.values()
            )
            assert abs(money + sum(c * p + D(f) for _, _, c, p, f in fills)) < D("1e-20")
            results.append({s: (now.held(s, X), now.side[s].cash) for s in "RD"})
        assert results[0] == results[1]


def test_a_late_fill_reopens_a_closed_event_and_only_the_difference_is_kept():
    w = World().hold(r=2, d=1)
    stop = w.stops[X].id
    w.goal(d={X: weight(1)})
    w.look()  # learns the stop
    w.seq = 100
    order = "late"
    w.desk.journal.own(order, "D")
    late = w.trade(order, X, D(-1), 81, tell=False, seq=101)
    w.trade(stop, X, D(-2), 80, seq=102)
    out = w.look()  # the account shows 0, the books still 1
    assert any("different quantities" in a.text for a in out if isinstance(a, live.Alert))
    assert w.desk.journal.open_event(X)
    w.desk.record(late, w.now)
    w.look()
    assert w.desk.journal.open_event(X) is None and w.held() == (0, 0)


def test_the_correction_is_written_once():
    w = World().hold(r=2, d=1)
    stop = w.stops[X].id
    w.goal(d={X: weight(1)})
    w.look()
    w.trade(stop, X, D(-3), 80, seq=110)
    w.look()
    assert w.held() == (0, 0) and not w.state.corrections
    w.desk.journal.own("a", "D"), w.desk.journal.own("b", "R")
    one = w.trade("a", X, D(1), 82, tell=False, seq=105)  # both before the stop
    two = w.trade("b", X, D(-1), 82, tell=False, seq=106)
    w.desk.record(one, w.now)
    w.desk.record(two, w.now)
    assert w.desk.journal.open_event(X)
    w.look()
    assert w.held() == (0, 0)
    [row] = w.state.corrections
    assert D(row["R cash"]) == -D(row["D cash"]) == 2 and row["revision"] == "1"
    w.desk.record(one, w.now)
    w.look()
    assert len(w.state.corrections) == 1


def test_a_late_addition_during_an_event_is_cleaned_up_again():
    w = World().hold(r=1, d="-0.8")
    stop = w.stops[X].id
    w.goal(d={X: weight(-0.8)})
    w.look()
    w.desk.journal.own("late", "R")
    w.price[X] = D(80)
    w.trade(stop, X, D("-0.2"))
    w.trade("late", X, D("0.1"))
    w.moves = False
    w.run(steps=35)
    assert [a.quantity for a in w.sent] == [D("-0.1")] and w.held() == (0, 0)
    assert w.desk.journal.open_event(X) is None


def test_opposite_books_without_a_position_settle_only_in_a_clean_up():
    w = World().hold(r="0.8", d="-0.8")
    w.price[X] = D(90)
    w.state.paused = True
    w.goal(d={X: weight(-0.8, 90)})
    w.run()
    assert w.held() == (D("0.8"), D("-0.8"))  # an ordinary zero is left alone
    before = w.desk.books
    w.desk.clean([X], "test")
    old = {X: live.Quote(D(90), D(90), w.now - 6000)}
    out = w.look(quotes=old)
    assert any("no price to settle" in a.text for a in out if isinstance(a, live.Alert))
    assert w.held() == (D("0.8"), D("-0.8"))
    w.run()
    now = w.desk.books
    assert w.held() == (0, 0) and not w.sent and not w.state.cleaning
    assert now.side["R"].cash - before.side["R"].cash == D("0.8") * 90
    assert now.wallet() == before.wallet() and now.side["R"].fees == 0


def test_a_clean_up_sells_what_is_left_and_settles_at_that_price():
    w = World(fee="0.001").hold(r=1, d="-0.4")
    w.goal(d={X: weight(-0.4)})
    w.price[X] = D(90)
    w.desk.clean([X], "test")
    [order] = w.run()
    assert order.quantity == D("-0.6") and order.reduce_only and w.held() == (0, 0)
    assert not w.desk.trouble


@pytest.mark.parametrize("minutes, hours", [(-1, 0), (0, 168), (1, 168), (168 * 60, 336)])
def test_the_lock_ends_on_the_monday_strictly_after(minutes, hours):
    opening = live.hour_ms(MONDAY + 1)
    assert targets.lock_until(opening + minutes * 60_000) == opening + hours * HOUR


def test_a_stop_locks_both_strategies_through_a_restart():
    w = World().hold(r=1)
    stop = w.stops[X].id
    w.goal()
    w.look()
    w.price[X] = D(80)
    w.trade(stop, X, D(-1))
    w.later()
    w.restart(w.now - HOUR)
    w.goal(d={X: 0.5, Y: 0.5})
    assert {a.symbol for a in w.run()} == {Y}
    assert "locked after an account event" in [s[-1] for s in w.state.skipped]
    w.later(167)
    w.goal(d={X: 0.5, Y: 0.5})
    assert feeds.hour_of(w.now) == MONDAY + 169 and {a.symbol for a in w.run()} >= {X}


# --- R leftovers ----------------------------------------------------------------------------


def test_what_is_left_of_a_dropped_symbol_is_sold_once_an_hour_and_only_safely():
    w = World().hold(r="0.9", d="-0.8")
    w.goal(r={}, d={X: weight(-0.8)})
    [one] = w.run()
    assert one.quantity == D("-0.1") and one.reduce_only  # at most to a position of zero
    w.later()
    w.goal(r={}, d={X: weight(-0.8, equity=float(w.desk.books.side["D"].equity(w.price)))})
    assert not w.run() and w.held() == (D("0.8"), D("-0.8"))


def test_a_leftover_retry_waits_for_an_hour_and_an_explained_order():
    w = World().hold(r=1)
    w.fraction = D("0.5")
    w.goal(r={})
    assert [a.quantity for a in w.run(60)] == [D(-1)]
    w.restart(w.now - HOUR)
    assert not w.run()  # the same hour
    w.later()
    w.goal(r={})
    [second] = w.run()
    assert second.quantity == D("-0.5") and second.id != w.sent[0].id
    w.later()
    w.goal(r={})
    [third] = sends(w.look())
    w.desk.lose(third.id)
    w.later()
    w.goal(r={})
    assert not w.run()


def test_a_leftover_that_cannot_be_sent_is_not_tried_every_hour():
    w = World().hold(r=1)
    coarse = small.Spec(D(1), D(2), D(5), D(1000))
    w.contracts[X] = dataclasses.replace(w.contract, spec=coarse)
    for _ in range(3):
        w.goal(r={})
        assert not w.run()
        w.later()
    assert len([s for s in w.state.skipped if s[1] == "R"]) == 1
    del w.contracts[X]
    w.goal(r={})
    assert [a.quantity for a in w.run()] == [D(-1)]


def test_only_a_weight_of_zero_is_followed_up():
    w = World().hold(r=1)
    w.goal(r={X: weight(0.4)})
    assert not w.run()  # this week's change was already made
    w.later(168, minute=20)  # a new week, but the window was missed
    w.goal(r={X: weight(0.4), Y: 0.3})
    [order] = w.run()
    assert order.quantity == D("-0.6") and order.symbol == X  # only the safe part
    w.later()
    w.goal(r={X: weight(0.2), Y: 0.3})
    assert not w.run()


# --- targets that stop (L1-2, K10) ----------------------------------------------------------


def test_new_risk_stops_with_the_first_missing_target():
    w = World()
    w.signal = targets.Missing("working", waiting=True)
    assert not w.run() and "no targets" in w.desk.halts("D") and not w.alerts
    w.signal = targets.Missing("stopped")
    w.run(1)
    assert [a.urgent for a in w.alerts] == [True]


def test_a_long_break_is_counted_from_the_last_good_hour():
    w = World(outage=3).hold(r=1)
    w.goal(r={X: weight(1)})
    w.run()
    w.signal = targets.Missing("stopped")
    for hours in (1, 2):
        w.later()
        w.restart()  # does not start the count again
        assert not w.run() and w.desk.missed() == hours - 1
    w.later()
    w.now = live.hour_ms(MONDAY + 4) + live.WINDOW - 1
    assert not w.run(1) and w.desk.missed() == 2
    [order] = sends(w.look())
    assert order.quantity == -1 and order.id.startswith("dA-")
    w.goal(r={X: weight(1)}, d={X: 0.5})  # targets are back in the middle of it
    w.carry_out([order])
    w.run()
    w.later()
    w.goal(d={X: 0.5})
    assert not w.run() and w.held() == (0, 0)  # and stays out this week


@pytest.mark.parametrize("hours, cleaned", [(2, False), (3, True), (5, True)])
def test_a_break_that_nobody_saw_is_counted_before_the_new_target(hours, cleaned):
    w = World(outage=2).hold(r=1)
    w.goal(r={X: weight(1)})
    w.look()
    w.later(hours)  # the program was off, and the first thing it sees is a good target
    w.restart(w.now)
    w.goal(r={X: weight(1)})
    sent = w.run()
    assert [a.quantity for a in sent] == ([D(-1)] if cleaned else [])
    assert all(a.id.startswith("dA-") for a in sent)
    assert not w.state.clearing and w.desk.missed() == 0


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("seen", [False, True])
@pytest.mark.parametrize("late, cleaned", [(-1, False), (0, True), (1, True)])
def test_targets_that_come_back_as_the_window_ends(late, cleaned, seen, restart):
    w = World(outage=1).hold(r=1)
    w.goal(r={X: weight(1)})
    w.look()
    w.later(minute=0)
    opening = w.now
    if seen:  # they were there once inside the window
        w.goal(r={X: weight(1)})
        w.look()
    w.signal = targets.Missing("stopped")
    w.now = opening + live.WINDOW - 1
    w.look()
    assert not w.state.clearing
    w.now = opening + live.WINDOW + late
    if restart:
        w.restart()
    w.goal(r={X: weight(1)})
    assert urgent(w.look()) == ([-1] if cleaned and not seen else [])
    assert w.state.good == MONDAY + 2


@pytest.mark.parametrize("back", [False, True])
@pytest.mark.parametrize("filled", ["0.5", "0"])
def test_a_clean_up_waits_for_an_order_without_an_answer(back, filled):
    w = World(outage=1)
    w.goal(d={X: 0.5})
    [order] = sends(w.look())
    w.desk.lose(order.id)
    w.later(minute=11)
    w.signal = targets.Missing("stopped")
    assert not w.run() and w.state.clearing  # nothing is held, but something may come
    w.restart()
    w.later()
    if back:
        w.goal(d={Y: 0.5})
        assert not w.run()
    if D(filled):
        w.trade(order.id, X, D(filled))
        w.protect(X, D(80))
    w.desk.finish(order.id, D(filled))
    w.later()
    if back:
        w.goal(d={X: 0.5})
    sent = w.run()
    if D(filled):
        assert sent[0].quantity == D("-0.5") and sent[0].id.startswith("dA-")
        assert len(sent) == 1 and w.held() == (0, 0)  # and X stays out this week
    else:
        assert [a.quantity for a in sent] == ([D("0.6")] if back else [])
    assert not w.state.clearing


def test_without_a_limit_a_long_break_keeps_the_protected_position():
    w = World(outage=None).hold(r=1)
    w.signal = targets.Missing("stopped")
    w.later(40)
    assert not w.run() and w.held() == (1, 0)


# --- account limits (K4, K5, K8, K11, K12) --------------------------------------------------


def test_the_daily_limit_stops_at_the_exact_value_and_ends_at_midnight():
    for price, stopped in (("90.01", False), ("90", True)):
        w = World(daily=D("0.04")).hold(r=1)
        w.price[X] = D(price)
        w.look()
        assert ("daily loss" in w.desk.halts("D")) is stopped
    w.price[X] = D(100)
    w.look()
    assert "daily loss" in w.desk.halts("D")  # a recovery does not lift it
    w.state.paused = True
    w.later(24)
    w.goal(r={X: weight(1)})
    w.look()
    assert "daily loss" not in w.desk.halts("D") and "paused by the user" in w.desk.halts("D")


def test_the_day_starts_from_the_wallet_and_not_from_the_cash():
    w = World(fee="0.001", daily=D("0.04"), daily_basis="day").hold(r=1, d="-0.4")
    w.price[X] = D(95)
    w.later(24)
    w.restart()
    w.goal(r={X: weight(1)})
    w.look()
    day = w.now // live.DAY
    base = w.desk._base(day)
    assert base.wallet() == 250 - D("0.14")  # fees only; the cash is 60 lower
    assert sum(b.cash for b in base.side.values()) == 250 - D("0.14") - 60
    assert w.desk.halts("D") == ["started inside this hour"]
    w.price[X] = D(83)  # 10.2 USDT below the wallet at midnight, 4 % of it is 9.99
    w.look()
    assert "daily loss" in w.desk.halts("D")
    w.look(complete=day * live.DAY - 1)
    assert "the day's starting money is unknown" in w.desk.halts("D")


def test_deposits_do_not_change_the_result():
    w = World().hold(r=1)
    w.wallet += 100
    w.look(deposits=D(100))
    assert not w.desk.trouble
    w.look()
    assert w.desk.trouble == ["the books and the wallet differ",
                              "the books and the account's equity differ"]  # fmt: skip


def test_a_winning_strategy_does_not_hide_the_other_one():
    shares = {"R": D("0.5"), "D": D("0.5")}
    w = World(daily=D("0.08"), shares=shares).hold(r=1, d=-1)
    w.price[X] = D("90")  # R lost 10, D won 10
    w.look()
    assert "daily loss of the strategy" in w.desk.halts("R")
    assert not [h for h in w.desk.halts("D") if "loss" in h]
    assert World(shares={"R": D(0), "D": D(1)}).look() is not None
    w = World(shares={"R": D(0), "D": D(1)})
    w.look()
    assert "daily loss of the strategy" in w.desk.halts("R")  # a share of zero is off


@pytest.mark.parametrize("action", ["keep", "clean"])
def test_the_drawdown_limit_lasts_until_the_user_resumes(action):
    w = World(fall=D("0.04"), on_fall=action).hold(r=1)
    w.goal(r={X: weight(1)})
    w.price[X] = D(90)
    w.run()
    assert w.state.fallen and w.held()[0] == (1 if action == "keep" else 0)
    w.price[X] = D(100)
    w.restart()
    w.look()
    assert "drawdown" in w.desk.halts("D")
    state, now = w.state, w.desk.equity
    with pytest.raises(rules.Hold):
        w.desk.resume(state.fall_version - 1, state.best, now, now, D(1))
    with pytest.raises(rules.Hold):
        w.desk.resume(state.fall_version, state.best, now - 2, now, D(1))
    w.desk.resume(state.fall_version, state.best, now, now, D(1))
    w.look()
    assert "drawdown" not in w.desk.halts("D")
    assert state.peak == now and state.best == 250  # the record keeps its own highest value


END = live.hour_ms(MONDAY + 1 + 26 * 168)


def result(**change):
    """What tools/d121_verdict.py returns, as far as it matters here."""
    body = {
        "campaign": "abc",
        "from": feeds.stamp(MONDAY + 1),
        "to": feeds.stamp(MONDAY + 1 + 26 * 168),
        "record_sha256": "a" * 64,
        "verdict": "PASS",
        "yearly_return": 0.2,
    }
    return {**body, **change}


def risk(w):
    """What the desk sends for a target of new risk in this hour."""
    w.goal(d={X: 0.5})
    return w.run()


def test_the_verdict_hour_stops_new_risk_until_a_verdict_and_a_decision():
    assert risk(World(now=END - live.HOUR + 60_000))
    assert not risk(World(now=END))
    w = World(now=END + HOUR)
    assert not risk(w)  # no verdict yet
    w.desk.hear_verdict(result(), w.now)
    assert not risk(w)  # a pass alone does not go on
    w.desk.go_on("a" * 64, w.now)
    w.restart(w.now - HOUR)
    assert risk(w)


@pytest.mark.parametrize("verdict", ["FAIL", "UNDECIDED"])
def test_only_a_pass_can_lift_the_stop_at_the_verdict(verdict):
    w = World(now=END + HOUR)
    w.desk.hear_verdict(result(verdict=verdict), w.now)
    with pytest.raises(rules.Hold):
        w.desk.go_on("a" * 64, w.now)
    w.restart(w.now - HOUR)
    with pytest.raises(rules.Hold, match="another verdict"):
        w.desk.hear_verdict(result(), w.now)  # the first one stays
    w.state.decided = "a" * 64
    assert not risk(w) and "waiting for the verdict" in w.desk.halts("D")


@pytest.mark.parametrize(
    "change",
    [
        {"campaign": "other"},  # with the same start
        {"from": feeds.stamp(MONDAY + 169)},
        {"to": feeds.stamp(MONDAY + 26 * 168)},
        {"record_sha256": ""},
        {"record_sha256": None},
        {"verdict": "pass"},
        {"verdict": ""},
    ],
)
def test_a_verdict_that_is_not_of_this_campaign_is_refused(change):
    w = World(now=END + HOUR)
    with pytest.raises(rules.Hold):
        w.desk.hear_verdict(result(**change), w.now)
    with pytest.raises(rules.Hold):
        w.desk.go_on("a" * 64, w.now)
    assert not w.state.verdict and not risk(w)


def test_nothing_about_the_verdict_can_be_approved_in_advance():
    w = World(now=END + HOUR - 1)
    with pytest.raises(rules.Hold, match="cannot be judged yet"):
        w.desk.hear_verdict(result(), w.now)
    with pytest.raises(rules.Hold):
        w.desk.go_on("a" * 64, w.now)
    w.now += 1
    w.desk.hear_verdict(result(), w.now)
    with pytest.raises(rules.Hold, match="another verdict"):
        w.desk.go_on("b" * 64, w.now)  # a decision about something else
    assert not risk(w)


def test_targets_of_another_campaign_are_not_used():
    w = World()
    w.goal(d={X: 0.5})
    w.signal = dataclasses.replace(w.signal, campaign="other")
    assert not w.run() and "no targets" in w.desk.halts("D")


def stopped(w, orders):
    """An event finished by orders of these kinds."""
    event = w.desk.journal.begin(X, orders[0])
    for i, kind in enumerate(orders):
        name = f"{event.id}-{i}"
        w.desk.journal.own(name, event.id, kind)
        w.trade(name, X, D("-0.5") if len(orders) > 1 else D(-1), 90)
    w.look()
    assert event.closed is not None
    return event


@pytest.mark.parametrize(
    "orders, count",
    [
        ([ledger.STOP], 1),
        ([ledger.EMERGENCY], 0),
        ([ledger.CLEAN], 0),
        ([ledger.STOP, ledger.EMERGENCY], 1),
        ([ledger.EMERGENCY, ledger.STOP], 1),
        ([ledger.STOP, ledger.STOP], 1),
    ],
)
def test_a_stop_event_counts_once_however_it_was_finished(orders, count):
    w = World(rest=live.Rest(1, HOUR, HOUR)).hold(r=1)
    stopped(w, orders)
    assert len(w.desk.journal.stops()) == count and w.desk.resting() is bool(count)
    w.desk.record(next(reversed(w.desk.journal.fills.values())), w.now)  # repeated
    w.restart()
    w.look()
    assert len(w.desk.journal.stops()) == count and w.desk.resting() is bool(count)


def test_rest_after_stops_in_a_row_and_a_clean_up_does_not_reset_it():
    w = World(rest=live.Rest(2, 3 * HOUR, 5 * HOUR)).hold(r=1)
    stopped(w, [ledger.STOP])
    assert not w.desk.resting()
    w.now += HOUR
    w.hold(r=1)
    stopped(w, [ledger.EMERGENCY])
    w.now += HOUR
    w.hold(r=1)
    second = w.now
    stopped(w, [ledger.STOP])
    assert w.desk.resting()
    for now, rests in ((second + 5 * HOUR - 1, True), (second + 5 * HOUR, False)):
        w.now = now
        w.look()
        assert w.desk.resting() is rests


def test_the_partly_filled_stop_is_finished_by_an_emergency_order():
    w = World().hold(r=2)
    stop = w.stops[X].id
    w.goal(r={X: weight(2)})
    w.look()
    w.price[X] = D(80)
    w.trade(stop, X, D(-1))
    w.stops.clear()
    w.moves = False
    w.run(40)
    assert [a.quantity for a in w.sent] == [D(-1)] and w.held() == (0, 0)
    assert len(w.desk.journal.stops()) == 1 and len(w.desk.journal.events) == 1


# --- money (L25) ----------------------------------------------------------------------------


def pay(j, rate, amount, at=5000, mark=100):
    paid = None if amount is None else D(str(amount))
    j.add_funding(ledger.Funding(f"p{at}", at, X, D(str(rate)), D(mark), paid))


@pytest.mark.parametrize(
    "held, rate, paid", [(1, "0.01", -1), (-1, "0.01", 1), (1, "-0.01", 1), (-1, "-0.01", -1)]
)
def test_longs_pay_a_positive_rate(held, rate, paid):
    j = book(held)
    pay(j, rate, paid)
    pay(j, rate, paid)  # repeated
    assert j.books().side["R"].funding == paid and j.books().wallet() == 250 + paid


def test_funding_of_opposite_books_adds_up_to_nothing():
    j = book(1, -1)
    pay(j, "0.01", None)
    now = j.books()
    assert (now.side["R"].funding, now.side["D"].funding) == (-1, 1) and now.wallet() == 250


def test_only_a_rounding_difference_is_given_to_a_strategy():
    j = book(1, -3)
    pay(j, "0.01", "2.0000000005")
    assert j.books().side["D"].funding == D("3.0000000005") and not j.books().problems
    for amount in ("2.1", None):
        j = book(1, -3)
        pay(j, "0.01", amount)
        now = j.books()
        assert now.problems and now.side["D"].funding == 0
        assert now.wallet() == 250 + D(amount or 0)  # still what the account shows


def test_midnight_is_rebuilt_with_its_own_settlement():
    j = book(1)
    day = 10 * live.DAY
    pay(j, "0.01", -1, at=day)
    j.own("later", "R")
    put(j, 9, "later", -1, price=50, at=day)
    assert j.books(until=day).wallet() == 249 and j.books(until=day).held("R", X) == 1
    assert j.books().wallet() == 199
    assert j.books(until=day - 1).wallet() == 250


def test_an_execution_of_a_stranger_is_never_shared_out():
    w = World().hold(r=1, d=1)
    w.trade("app", X, D(-1))
    w.goal(d={X: weight(1), Y: 0.5})
    assert not w.run() and w.held() == (1, 1)
    assert any("belongs to no order" in a.text and a.urgent for a in w.alerts)


def test_an_execution_of_another_contract_is_not_booked():
    w = World()
    w.goal(d={X: 0.5})
    [order] = sends(w.look())
    fill = w.trade(order.id, Y, order.quantity)
    w.desk.record(fill, w.now)
    w.desk.finish(order.id, order.quantity)
    assert w.held(Y) == (0, 0) == w.held() and w.desk.pending(X)  # the order is not over
    w.restart(w.now - HOUR)
    out = w.look()
    assert any("XUSDT" in a.text and "YUSDT" in a.text and a.urgent for a in alerts(out))
    assert w.desk.trouble and not w.run()


@pytest.mark.parametrize("kind", ["stop", "known stop", "emergency"])
def test_an_account_order_of_another_contract_is_not_booked_either(kind):
    w = World().hold(r=2)
    w.goal()
    w.look()
    order = w.stops[X].id
    if kind == "known stop":
        w.trade(order, X, D(-1))
    if kind == "emergency":
        w.stops.clear()
        w.look()
        w.now += 30_000
        [send] = sends(w.look())
        order = send.id
    held = w.held()
    w.trade(order, Y, D(-1))
    assert w.held() == held and w.held(Y) == (0, 0)
    w.look()
    assert any("YUSDT" in text for text in w.desk.trouble)
    with pytest.raises(rules.Hold):
        j = book(1)
        stop_event(j)
        j.add_fill(ledger.Fill("z", 9, 9, Y, "stop", D(-1), D(80), D(0)))


def alerts(actions):
    return [a for a in actions if isinstance(a, live.Alert)]


def test_an_order_cannot_be_filled_beyond_itself():
    w = World()
    w.goal(d={X: 0.5})
    [order] = sends(w.look())
    with pytest.raises(rules.Hold):
        w.trade(order.id, X, order.quantity * 2)
    with pytest.raises(rules.Hold):
        w.desk.finish(order.id, -order.quantity)


# --- first day (L8) -------------------------------------------------------------------------


def paper(weeks=2, seed=1, start=MONDAY):
    """What the registered code would store, and the same with a later start."""
    n = weeks * 168 + 24
    hours, rng = np.arange(3, n, 4), np.random.default_rng(seed)
    points, side = rng.uniform(60, 100, (n, 4)), rng.choice([-1, 1], (n, 4))
    points[hours[1]] = 100  # certainly a full decision
    plan, limit = next(iter(rec.PLANS.values()))

    def rows(begin):
        out = rec.exposures(rec.recorded(hours, begin), points, side, plan, limit)
        return {start + i: r for i, r in enumerate(out.tolist())}

    return rows


TOP = [X, Y, *(f"C{i}USDT" for i in range(8))]


def record(base, hour, week=None, start=MONDAY):
    rows = {h: r for h, r in base.items() if h < hour}
    monday = targets.week_of(hour)
    if week is None:
        week = {"hour": monday, "factor": 1.5, "top": TOP, "weights": {X: 0.2}}
    return targets.Record("registered", "abc", start, week, rows)


@pytest.mark.parametrize("late", [0, 1])
def test_the_first_day_equals_the_registered_code_started_later(late):
    rows = paper()
    base, wanted, first = rows(0), rows(late * 168), MONDAY + late * 168
    different = 0
    for hour in range(first + 1, first + 49):
        got = targets.confidence(record(base, hour), first, hour)
        assert np.abs(np.subtract(got, wanted[hour - 1])).max() < 1e-14
        different += got != base[hour - 1]
        assert hour < first + 21 or got == base[hour - 1]  # from 21:00 the stored row itself
    assert (different > 0) == bool(late)


def test_the_first_hour_needs_only_the_row_that_exists():
    base = {MONDAY: [0.12, 0, 0, 0]}
    assert targets.confidence(record(base, MONDAY + 1), MONDAY, MONDAY + 1) == [0.12, 0, 0, 0]
    with pytest.raises(targets.Missing, match="before the first"):
        targets.confidence(record(base, MONDAY + 1), MONDAY + 168, MONDAY + 1)


@pytest.mark.parametrize(
    "size, fits", [(0.7199, True), (0.72, True), (0.72 + 9e-13, True), (0.72 + 2e-12, False)]
)
def test_a_full_decision_survives_the_rounding(size, fits):
    kept, base = [], {}
    for k in range(9):
        kept.append(size)
        base |= dict.fromkeys(range(MONDAY + 4 * k, MONDAY + 4 * k + 4), 0)
        for h in range(MONDAY + 4 * k, MONDAY + 4 * k + 4):
            base[h] = [sum(kept[-6:]) / 6, 0, 0, 0]
    hour = MONDAY + 36
    if fits:
        assert targets.confidence(record(base, hour), MONDAY, hour) == base[hour - 1]
    else:
        with pytest.raises(targets.Missing, match="larger than its plan"):
            targets.confidence(record(base, hour), MONDAY, hour)


def test_a_missing_or_changed_row_holds():
    base, hour = paper()(0), MONDAY + 40
    for change in ("gone", "changed"):
        rows = dict(base)
        if change == "gone":
            del rows[MONDAY + 5]
        else:
            rows[MONDAY + 5] = [x + 1e-9 for x in rows[MONDAY + 5]]
        with pytest.raises(targets.Missing):
            targets.confidence(record(rows, hour), MONDAY, hour)


# --- the recorder's status (L1-1) -----------------------------------------------------------


def status(now, **change):
    hour = feeds.stamp(feeds.hour_of(now))
    at = feeds.datetime.fromtimestamp((now - 1000) / 1000, feeds.UTC).isoformat()
    base = {"status": "running", "problem": None, "settled": hour}
    out = dict(mode="registered", campaign="abc", start=feeds.stamp(MONDAY), hour=hour, at=at)
    return {**out, "base": {**base, **change.pop("base", {})}, **change}


def moment(ms):
    return feeds.datetime.fromtimestamp(ms / 1000, feeds.UTC).isoformat()


def test_targets_of_one_hour():
    hour = MONDAY + 30
    now, base = live.hour_ms(hour) + 5000, paper()(0)
    got = targets.read(status(now), record(base, hour), MONDAY, now)
    assert got.hour == hour and got.week == MONDAY and got.strength == {X: 0.2}
    assert got.confidence["BTCUSDT"] == base[hour - 1][0] * 1.5
    small_only = status(now) | {"small": {"status": "held"}, "limits": {"reason": "x"}}
    assert targets.read(small_only, record(base, hour), MONDAY, now) == got


@pytest.mark.parametrize(
    "change, waiting",
    [
        (lambda now: dict(at=moment(now - 180_001)), False),
        (lambda now: dict(at=moment(now + 1)), False),
        (lambda now: dict(at="?"), False),
        (lambda now: dict(campaign="other"), False),
        (lambda now: dict(mode="trial"), False),
        (lambda now: dict(start=feeds.stamp(MONDAY + 168)), False),
        (lambda now: dict(hour=feeds.stamp(feeds.hour_of(now) - 1)), True),
        (lambda now: dict(base={"settled": feeds.stamp(feeds.hour_of(now) - 1)}), True),
        (lambda now: dict(base={"status": "late"}), True),
        (lambda now: dict(base={"status": "held", "problem": {"reason": "x"}}), False),
        (lambda now: dict(base={"status": "ended"}), False),
    ],
)
def test_a_status_that_does_not_fit_gives_no_targets(change, waiting):
    hour = MONDAY + 30
    now, base = live.hour_ms(hour) + 5000, paper()(0)
    with pytest.raises(targets.Missing) as missing:
        targets.read(status(now, **change(now)), record(base, hour), MONDAY, now)
    assert missing.value.waiting is waiting


def test_a_status_of_exactly_three_minutes_is_still_used():
    hour = MONDAY + 30
    now, base = live.hour_ms(hour) + 200_000, paper()(0)
    assert targets.read(status(now, at=moment(now - 180_000)), record(base, hour), MONDAY, now)


def test_rows_that_do_not_belong_to_the_hour_give_no_targets():
    hour = MONDAY + 30
    now, base = live.hour_ms(hour) + 5000, paper()(0)
    for bad in (
        record(base, hour - 1),
        record(base, hour + 1),
        record(base, hour, {"hour": MONDAY, "shortage": "x"}),
        record(base, hour, {"hour": MONDAY - 168, "factor": 1, "weights": {}}),
        dataclasses.replace(record(base, hour), week=None),
        dataclasses.replace(record(base, hour), mode="trial"),
    ):
        with pytest.raises(targets.Missing):
            targets.read(status(now), bad, MONDAY, now)


def spoil(**change):
    """A weekly decision with something wrong in it; None takes the entry away."""
    week = {"hour": MONDAY, "factor": 1.5, "top": TOP, "weights": {X: 0.2}, **change}
    return {k: v for k, v in week.items() if v is not None}


@pytest.mark.parametrize(
    "week",
    [
        *(spoil(factor=f) for f in (None, "1.5", True, 0.49, 2.01, float("nan"), float("inf"))),
        *(spoil(top=t) for t in (None, 5, TOP[:9], [X] * 10)),
        *(spoil(weights=w) for w in (None, [X], {"ZUSDT": 0.1}, {X: 0}, {X: -0.1}, {X: 0.2501})),
        *(spoil(weights=w) for w in ({X: "0.2"}, {X: True}, {X: float("nan")})),
        spoil(weights=dict.fromkeys(TOP[:4], 0.1)),
        ["hour"],
        "text",
        7,
    ],
)
def test_a_damaged_weekly_decision_gives_no_targets(week):
    hour = MONDAY + 30
    now, base = live.hour_ms(hour) + 5000, paper()(0)
    with pytest.raises(targets.Missing) as missing:
        targets.read(status(now), record(base, hour, week), MONDAY, now)
    assert not missing.value.waiting


@pytest.mark.parametrize("factor", [0.5, 2.0])
def test_the_edges_of_the_weekly_factor_are_valid(factor):
    hour = MONDAY + 30
    now, week = live.hour_ms(hour) + 5000, spoil(factor=factor, weights={X: factor / 6})
    assert targets.read(status(now), record(paper()(0), hour, week), MONDAY, now).strength


@pytest.mark.parametrize(
    "row", [[0, 0, 0], [0] * 5, [], None, 3, "0000", ["0"] * 4, [True] * 4, [float("nan")] * 4]
)
def test_a_damaged_hourly_row_gives_no_targets(row):
    hour = MONDAY + 30
    now, base = live.hour_ms(hour) + 5000, paper()(0)
    base[MONDAY + 7] = row
    with pytest.raises(targets.Missing) as missing:
        targets.read(status(now), record(base, hour), MONDAY, now)
    assert not missing.value.waiting


@pytest.mark.parametrize(
    "change",
    [dict(base=None), dict(base=[1]), dict(at=5), dict(at="2027-01-04T01:00:00"), dict(hour=None)],
)
def test_a_damaged_status_gives_no_targets(change):
    hour = MONDAY + 30
    now, base = live.hour_ms(hour) + 5000, paper()(0)
    for shown in ({**status(now), **change}, [], None, "x"):
        with pytest.raises(targets.Missing) as missing:
            targets.read(shown, record(base, hour), MONDAY, now)
        assert not missing.value.waiting


def test_a_recorder_that_fell_behind_is_not_just_working():
    hour = MONDAY + 30
    now, base = live.hour_ms(hour) + 5000, paper()(0)
    late = feeds.stamp(hour - 2)
    cases = [
        (status(now, hour=late), record(base, hour)),
        (status(now, base={"settled": late}), record(base, hour)),
        (status(now, base={"status": "late", "settled": late}), record(base, hour)),
        (status(now), record(base, hour - 2)),
        (status(now), dataclasses.replace(record(base, hour), week=None)),
    ]
    for shown, rows in cases:
        with pytest.raises(targets.Missing) as missing:
            targets.read(shown, rows, MONDAY, now)
        assert not missing.value.waiting
    first = live.hour_ms(MONDAY + 1) + 5000
    with pytest.raises(targets.Missing) as missing:  # nothing exists before the first hour
        shown = status(first, base={"status": "waiting", "settled": None})
        targets.read(shown, record(base, MONDAY), MONDAY, first)
    assert missing.value.waiting


def test_only_real_numbers_and_times_with_a_zone_count():
    assert all(map(targets.number, (0, 1, -0.5)))
    assert not any(map(targets.number, (True, False, "1", None, float("nan"), float("inf"), [1])))
    hour = MONDAY + 30
    now, base = live.hour_ms(hour) + 5000, paper()(0)
    local = feeds.datetime.fromtimestamp((now - 1000) / 1000).isoformat()  # right, but unmarked
    with pytest.raises(targets.Missing):
        targets.read(status(now, at=local), record(base, hour), MONDAY, now)


def files(folder, now, hour, base="[0,0,0,0]", week=None):
    store = feeds.Store(folder / "inputs.sqlite")
    store.bind(feeds.Identity("registered", "abc", MONDAY, "pool", "key"))
    week = json.dumps(spoil()) if week is None else week
    store.add("weeks", 1, [(MONDAY, week)])
    store.add("base", 1, [(h, "[0,0,0,0]") for h in range(MONDAY, hour - 1)])
    store.add("base", 1, [(hour - 1, base)])
    store.db.close()
    (folder / "status.json").write_text(json.dumps(status(now)), "utf-8")
    return folder / "status.json", folder / "inputs.sqlite"


def test_good_files_give_targets(tmp_path):
    now, hour = live.hour_ms(MONDAY + 1) + 5000, MONDAY + 1
    got = targets.signal(*files(tmp_path, now, hour), MONDAY, now)
    assert isinstance(got, targets.Targets) and (got.campaign, got.strength) == ("abc", {X: 0.2})


@pytest.mark.parametrize("damage", ["week", "base", "status", "gone", "rubbish"])
def test_damaged_files_warn_and_protection_goes_on(tmp_path, damage):
    w = unprotected()
    hour = feeds.hour_of(w.now)
    bad = {damage: "{"} if damage in ("week", "base") else {}
    shown, inputs = files(tmp_path, w.now, hour, **bad)
    if damage == "status":
        shown.write_text("{", "utf-8")
    elif damage == "gone":
        shown.unlink()
    elif damage == "rubbish":
        inputs.write_bytes(b"not a database" * 100)
    got = targets.signal(shown, inputs, MONDAY, w.now)
    assert isinstance(got, targets.Missing) and not got.waiting
    w.signal = got
    out = w.look()
    assert changes(out) == [D(80)] and any("no targets" in a.text for a in alerts(out))
    w.now += 30_000
    assert urgent(w.look()) == [-1]


def test_the_recorder_file_is_only_read(tmp_path):
    path = tmp_path / "inputs.sqlite"
    store = feeds.Store(path)
    store.bind(feeds.Identity("registered", "abc", MONDAY, "pool", "key"))
    store.add("weeks", 1, [(MONDAY, json.dumps({"hour": MONDAY}))])
    store.add("base", 1, [(MONDAY + i, "[0,0,0,0]") for i in range(4)])
    before = path.read_bytes()
    got = targets.read_record(path, MONDAY + 3)
    assert got.week == {"hour": MONDAY} and max(got.base) == MONDAY + 3
    assert (got.mode, got.campaign, got.start) == ("registered", "abc", MONDAY)
    store.add("base", 1, [(MONDAY + 4, "[0,0,0,0]")])  # the writer is not kept waiting
    assert path.read_bytes() != before
    with pytest.raises(targets.Missing):
        targets.read_record(tmp_path / "none.sqlite", MONDAY)
    assert not (tmp_path / "none.sqlite").exists()


# --- against the small reference account ----------------------------------------------------


class Flat:
    """Hours that open and close at the same price, as the reference account needs them."""

    def __init__(self, prices):
        self.prices = prices

    def bar(self, symbol, hour):
        return (self.prices[symbol][hour],) * 4

    def funding(self, symbol, hour):
        return None

    def daily_turnover(self, symbol, hour):
        return 3e8

    def delisted(self, symbol, hour):
        return False


def both(seed, crossing, restart=False, spec=SPEC):
    """The same random targets through the reference account and through the desk."""
    rng = random.Random(seed)
    hours = 60
    walk = {s: [100.0] for s in (X, Y)}
    for s in walk:
        for _ in range(hours):
            walk[s].append(round(walk[s][-1] * (1 + rng.uniform(-0.004, 0.004)), 2))
    rate = rules.cost_rate(3e8)
    # Limits and the stop far away; the fee of the reference includes its slippage.
    w = World(fee=str(rate), exposure=D(9), distance=D("0.9"), buffer=D(0), leverage=D(1))
    w.contract = dataclasses.replace(w.contract, spec=spec, mmr=D(0), leverage=(D(1), D(1)))
    w.spec = spec
    account = small.SmallAccount.start(D(250), 0)
    exchange, market = small.Exchange({X: spec, Y: spec}), Flat(walk)
    r = {}
    for i in range(hours):
        if i:
            account.settle(market, i)
            w.later()
        w.price = {s: D(str(walk[s][i])) for s in walk}
        if i == 0:
            r = {X: rng.uniform(0.1, 0.3), Y: rng.uniform(0.1, 0.3)}
        sign = rng.choice([-1, 1]) if crossing else 1
        d = {s: sign * rng.uniform(0.05, 0.6) for s in (X, Y) if rng.random() < 0.8}
        account.trade(market, exchange, {"R": r if i == 0 else None, "D": d})
        w.goal(r, d)
        if restart:
            w.restart(w.now - HOUR)
        w.run(16)
        yield i, account, w


@pytest.mark.parametrize("restart", [False, True])
def test_same_direction_orders_equal_the_reference_account(restart):
    for _, account, w in both(3, crossing=False, restart=restart):
        for name in "RD":
            mine = w.desk.books.side[name]
            assert mine.quantity == account.books[name].quantity
            assert abs(mine.equity(w.price) - account.books[name].equity) < D("1e-15")
    assert not w.desk.trouble and w.state.skipped


def test_orders_through_zero_differ_only_by_the_minimum_value():
    differs, fine = 0, small.Spec(D("0.01"), D("0.01"), D(5), D(1000))
    for _, account, w in both(4, crossing=True, spec=fine):
        for name in "RD":
            for s in (X, Y):
                gap = abs(w.desk.books.held(name, s) - account.books[name].quantity.get(s, D(0)))
                row = [str(feeds.hour_of(w.now)), name, s]
                small_piece = any(k[:3] == row and k[-1] == "notional" for k in w.state.skipped)
                assert small_piece or gap * w.price[s] < 6
                differs += bool(gap)
        assert not w.desk.trouble
    assert differs


# --- the whole ------------------------------------------------------------------------------


def test_limits_have_no_default():
    for item in dataclasses.fields(live.Limits):
        assert item.default is item.default_factory is dataclasses.MISSING
    for bad in (dict(exposure=D(0)), dict(daily_basis="x"), dict(outage=0), dict(shares={})):
        with pytest.raises(rules.Hold):
            limits(**bad)


def test_the_first_activation_needs_a_monday_and_the_whole_capital():
    for first, wallet in ((MONDAY + 1, 250), (MONDAY - 168, 250), (MONDAY, "249.99")):
        with pytest.raises(rules.Hold):
            live.State.begin(D(250), D(0), "abc", MONDAY, first, D(wallet))
    w = World()
    w.wallet = D(100)  # a loss later does not keep the desk from working
    w.desk.state.base_wallet = D(100)
    assert not w.look() and not w.desk.trouble


def test_a_changed_value_or_code_locks_the_desk():
    w = World()
    w.desk.fingerprint = "other"
    w.goal(d={X: 0.5})
    assert not w.run() and w.desk.halts("D") == ["locked"]


def test_a_restart_inside_the_hour_does_not_revive_the_signal():
    w = World()
    w.goal(d={X: 0.5})
    [order] = sends(w.look())  # saved before it is sent
    w.restart()
    assert not sends(w.look())  # only the order that is already out is followed
    w.carry_out([order])
    w.goal(d={X: 0.5, Y: 0.5})
    assert not w.run() and w.held() == (0, D("0.6"))
    w.later()
    w.goal(d={X: 0.5, Y: 0.5})
    assert {a.symbol for a in w.run()} == {Y}


@pytest.mark.parametrize("seed", range(6))
def test_random_trouble_never_breaks_the_books_or_leaves_a_position_unprotected(seed):
    rng = random.Random(seed)
    w = World(fee="0.0005", rest=live.Rest(3, 6 * HOUR, 3 * HOUR), exposure=D("1.5"))
    for hour in range(240):
        if hour:
            w.later()
        for s in w.price:
            w.price[s] = max(
                (
                    w.price[s]
                    * D(
                        str(
                            rng.choice([0.7, 1.4])
                            if rng.random() < 0.1
                            else rng.uniform(0.95, 1.05)
                        )
                    )
                ).quantize(D("0.01")),
                D(5),
            )
        r = {s: rng.uniform(0.05, 0.5) for s in (X, Y)} if feeds.hour_of(w.now) % 168 == 1 else {}
        w.goal(r, {s: rng.uniform(-0.5, 0.5) for s in (X, Y) if rng.random() < 0.8})
        w.fraction = rng.choice([D(1), D(1), D("0.5"), D(0)])
        w.moves = rng.random() < 0.9
        w.state.paused = rng.random() < 0.1
        if rng.random() < 0.3:
            w.restart(w.now - rng.choice([0, HOUR]))
        for s, stop in list(w.stops.items()):
            if pieces.passed(w.position[s], stop.price, w.price[s]):
                w.trade(stop.id, s, stop.quantity)
        for _ in range(45):
            net = {s: abs(q) for s, q in w.position.items()}
            actions = w.look()
            for a in sends(actions):
                if a.reduce_only:
                    assert a.quantity * w.position[a.symbol] < 0
                    assert abs(a.quantity) <= net[a.symbol]
                else:
                    assert a.stop is not None and not w.state.paused
            w.carry_out(actions)
            w.now += 1000
            now = w.desk.books
            for s in (X, Y):
                assert now.position(s) == w.position.get(s, D(0))
            assert abs(now.wallet(w.average) - w.wallet) < D("1e-9")
        assert not w.desk.trouble
        for s, q in w.position.items():
            assert s in w.state.watch or pieces.covers(
                w.stops[s],
                pieces.Position(q, w.average[s], w.price[s]),
                D(0) if q > 0 else D(10**9),
            )
    assert len(w.sent) > 10 and w.desk.journal.events
