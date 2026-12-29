"""The scenario of the demo check through the real runner, on an invented exchange (M2-22e, PR 3)."""

import asyncio
import copy
import dataclasses
import json
import shutil
import sqlite3
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal as D
from pathlib import Path

import pytest

pytest.importorskip("numpy")
from test_d121_live_demo import (
    CREATE,
    MONDAY,
    STOP,
    UID,
    ApiCredential,
    Fake,
    ManualClock,
    RestClient,
    Rig,
    Secret,
    X,
    Y,
    bybit,
    feeds,
    guard,
    live,
    loop,  # noqa: F401
    offline,  # noqa: F401
    run,
    wait,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
try:
    import d121_demo_play as play
finally:
    sys.path.pop(0)

A, B = X, Y
TUESDAY = MONDAY + 24 + 9
QUERY = "/v5/user/query-api"


class World(Fake):
    """Settlements every eight hours, announced as the real tickers do."""

    def market_tickers(self, p):
        every = 8 * live.HOUR
        coming = (self.now() // every + 1) * every
        plan = {"nextFundingTime": str(coming), "fundingIntervalHour": "8"}
        row = super().market_tickers(p)["list"][0]
        return {"list": [plan | row]}


class Stage(Rig):
    def __init__(self, folder, bundle=1, before=TUESDAY - 1, start=True, name="play"):
        self.folder, self.bundle = folder / name, bundle
        self.folder.mkdir()
        self.status = folder / "paper.json"
        self.config = play.config(str(UID), None, self.status, self.folder, bundle)
        self.path = self.folder / "desk.sqlite"
        self.clock = ManualClock(datetime.fromtimestamp(0, UTC))
        self.to(before, 30 * 60_000)
        self.fake = World(self.clock)
        self.fake.key, self.fake.secret = "PLAIN-KEY-77", "PLAIN-SECRET-88"
        self.fake.price = {A: D(20), B: D(20)}
        self.others, self.recording, self.away = (lambda: ""), True, 0
        self.store = self.file()
        self.write_status()
        if start:
            self.plan = wait(play.prepare(self.config, self.store, self.reach(), bundle, A, B))
            self.start()
            self.tick(2)
            self.to(self.plan.h0, 20_000)

    def file(self):
        return run.Store(self.path, self.config.account, f"check-{self.bundle}")

    def reach(self):
        self.keep = play.Keep(self.fake, self.folder, self.fake.now, True)
        key, secret = Secret(self.fake.key), Secret(self.fake.secret)
        credential = ApiCredential(key, secret, self.clock.now())
        rest = RestClient(bybit.settings(), credential, self.clock, self.keep, None)
        known = {s: feeds.Contract(s, i, 1000, 0, "", 8, 0, 0) for s, i in ((X, 7), (Y, 8))}
        return bybit.Exchange(rest, str(UID), known)

    def start(self):
        self.store = self.file()
        self.exchange = self.reach()
        watcher = play.Ears(self.exchange.rest, self.keep)
        watcher.up, self.fake.watcher = True, watcher
        self.runner = play.Player(
            self.config, self.store, self.exchange, watcher, self.keep, self.cut
        )
        self.runner.others = self.others
        self.plan = self.runner.plan

    def cut(self, length):
        self.away = self.fake.now() + length

    def write_status(self):
        if self.recording:
            at = datetime.fromtimestamp(self.fake.now() / 1000, UTC).isoformat()
            self.status.write_text(json.dumps({"at": at}), "utf-8")

    def tick(self, times=1, every=1000):
        for _ in range(times):
            self.write_status()
            self.runner.watcher.up = self.fake.now() >= self.away
            wait(self.runner.tick())
            self.later(every)

    def next(self, ticks=8):
        self.to(feeds.hour_of(self.fake.now()) + 1, 20_000)
        self.tick(ticks)

    def by_hand(self, symbol, order, part=None, by="CreateByClosing", **change):
        """A market order of the user in the app, which may be filled in parts."""
        whole = -self.fake.position[symbol]
        done = whole if part is None else part
        row = dict(
            orderId=order, orderLinkId="", symbol=symbol, qty=str(abs(whole)), createType=by,
            side="Buy" if whole > 0 else "Sell", orderType="Market", stopOrderType="",
            orderStatus="Filled" if done == whole else "PartiallyFilled",
            createdTime=str(self.fake.now()), cumExecQty=str(abs(done)),
        )  # fmt: skip
        self.fake.orders[order] = row | change
        self.fake.trade(symbol, done, order)

    def second_notice(self):
        self.next()
        self.later(live.WINDOW)
        self.tick(3)

    def passed(self):
        return [d["step"] for d in self.plan.done]

    def sent(self, path=CREATE):
        return len(self.fake.bodies(path))

    def reaches(self, name):
        """Go on hour by hour, helping where the user or the market has to."""
        if not self.plan.goals:
            self.tick(12)
        while self.plan.now.name != name or self.plan.passed or not self.plan.goals:
            assert not self.plan.over, (self.plan.over, self.passed())
            if self.plan.now.name == "T1" and self.plan.passed:
                self.fake.price |= {A: D(21), B: D("20.8")}
            elif self.plan.now.name == "T7" and not self.plan.passed:
                self.through_t7()
                continue
            hour = feeds.hour_of(self.fake.now()) + 1
            if self.plan.now.name == "T8a" and self.plan.passed:
                self.fake.rates[A, live.hour_ms(hour)] = D("0.0002")
            self.to(hour, 20_000)
            held = self.fake.position.get(B)
            if held and hour % 8 == 0:
                self.fake.pay(B, D("0.0001"))
                if A in self.fake.position:
                    self.fake.pay(A, D("0.0001"))
            if self.plan.passed and self.following() == name:
                self.tick()
                break
            self.tick(12)
        return self

    def following(self):
        steps = play.STEPS[self.bundle]
        return steps[self.plan.step + 1].name if self.plan.step + 1 < len(steps) else ""

    def through_t7(self):
        self.tick(3)
        self.later(12 * 60_000)
        self.tick(3)
        assert "kill this program" in self.alerts()[-1]
        self.later(20_000)
        self.start()
        self.tick(150)
        assert self.passed()[-1] == "T7"


REACHED = {}


def copied(old, folder):
    """The same moment on files of its own, after a restart of the program."""
    new = Stage(folder, old.bundle, start=False)
    old.store.db.commit()
    for file in old.folder.iterdir():
        if file.is_file():
            shutil.copy(file, new.folder / file.name)
    old.fake.watcher, watcher = None, old.fake.watcher
    new.fake = copy.deepcopy(old.fake)
    old.fake.watcher, new.clock = watcher, new.fake.clock
    new.write_status()
    new.start()
    new.tick(2)
    return new


@pytest.fixture
def t9(tmp_path, tmp_path_factory):
    """T9 has asked for the closing of B. The way there is walked only once."""
    if not REACHED:
        REACHED["T9"] = Stage(tmp_path_factory.mktemp("t9")).reaches("T9")
        REACHED["T9"].tick(4)
    s = copied(REACHED["T9"], tmp_path)
    assert not s.plan.over and len(s.plan.marks["asked"]) == 1
    return s


# --- the whole of both bundles --------------------------------------------------------------


def test_bundle_one_from_the_first_entry_to_the_empty_account(tmp_path):
    s = Stage(tmp_path).reaches("T9")
    f, seen = s.fake, {d["step"]: d["seen"] for d in s.plan.done}
    assert list(seen) == ["T1", "T2", "T3", "T4", "T5", "T6", "T7", "T8a", "T8b"]
    assert all(ms <= play.PROTECTED for ms in seen["T1"]["protected_ms"].values())
    assert seen["T1"]["liquidation"] and seen["T2"]["order"] == ["stop", "addition"]
    assert (seen["T3"]["same"], seen["T3"]["closer"]) == ("unchanged", "sent")
    assert 0 < D(seen["T4"]["left_usdt"]) < 5 and D(seen["T5"]["usdt"]) < 5
    assert "not the exchange" in seen["T6"]["withheld_by"]
    assert seen["T7"]["told_over"] == 1 and seen["T7"]["stream_down_ms"] >= 70_000
    assert s.held(A)[0] == D("1.0")  # what is asked for unchanged keeps its first quantity
    r, d = (D(seen["T8b"]["shares"][k]) for k in "RD")
    assert r == -d < 0
    s.tick(3)
    assert "close YUSDT" in s.alerts()[-1]
    before = s.sent()
    s.by_hand(B, "app1")
    s.tick(40)
    assert "close XUSDT" not in s.alerts()[-1]
    s.second_notice()
    assert "close XUSDT" in s.alerts()[-1] and not s.plan.over
    s.by_hand(A, "app2", by="CreateByUser")
    s.tick(5)
    assert not s.plan.over  # the lists of the exchange may still trail
    s.tick(30)
    assert s.plan.over == "passed" and s.runner.link.emptied and s.desk.state.paused
    assert s.sent() == before and not f.position and not f.stops
    names = [b["orderLinkId"] for b in f.bodies(CREATE)]
    assert len(names) == len(set(names)) == 10  # and four more in bundle 2
    with pytest.raises(SystemExit):
        s.start()


def shot(s, symbol, price):
    s.fake.price[symbol] = price
    s.fake.fire(symbol, price)


def test_bundle_two_shows_both_stops_and_the_locks(tmp_path):
    s = Stage(tmp_path, 2)
    s.tick(14)
    assert s.held(A) == (D("0.7"), D("0.7")) and s.held(B) == (D("0.7"), D("-0.4"))
    s.quiet()
    shot(s, A, D("19.89"))
    s.tick(5)
    assert s.held(A) == (0, 0) and s.fake.position[B]
    count = s.sent()
    s.next()
    shot(s, B, D("19.89"))
    s.tick(5)
    assert s.sent() == count and not s.plan.over
    s.later(live.WINDOW)
    s.tick(3)
    assert s.plan.marks[A]["result"] == "passed" and "result" not in s.plan.marks[B]
    s.start()  # an unplanned restart loses nothing
    s.tick(3)
    s.next()
    s.later(live.WINDOW)
    s.tick(3)
    assert s.plan.over == "passed" and s.sent() == count and s.desk.state.paused
    seen = s.plan.done[0]["seen"]
    assert seen[A]["ids"]["seq"] and D(seen[A]["trigger"]) and seen[A]["price"] == "19.89"
    run.leave(s.config, s.store, "finish", "", s.token())
    s.tick(30)
    assert s.runner.link.emptied


def token(self):
    state, link = self.desk.state, self.runner.link
    return run.approval(self.config, self.store.purpose, state, link)


Stage.token = token


def test_a_stop_before_both_books_are_there_counts_for_nothing(tmp_path):
    s = Stage(tmp_path, 2)
    while s.held(A)[1] == 0 and not s.fake.position.get(A):
        s.tick()
    s.fake.watcher.up = False
    s.away = s.fake.now() + 60_000  # D cannot follow R meanwhile
    s.tick(3)
    if not s.held(A)[1]:
        shot(s, A, D("19.89"))
    s.tick(80)
    assert "before both books" in s.plan.marks[A]["result"]


def test_bundle_two_without_a_stop_is_incomplete_after_a_day(tmp_path):
    s = Stage(tmp_path, 2)
    s.tick(14)
    for _ in range(24):
        s.next(2)
    assert "no stop fired" in s.plan.over and s.desk.state.paused
    run.leave(s.config, s.store, "finish", "", s.token())
    s.tick(40)
    assert s.runner.link.emptied and not s.fake.position


# --- the end of the week --------------------------------------------------------------------


@pytest.mark.parametrize(
    "hour, good",
    [(0, False), (1, True), (142, True), (143, False), (167, False), (168, False), (169, True)],
)
def test_bundle_two_ends_before_the_locks_do(hour, good):
    now = live.hour_ms(MONDAY + hour) - play.READY
    if good:
        h0 = play.first_hour(now, 2)
        assert h0 == MONDAY + hour
        latest = live.hour_ms(h0 + play.PATIENCE) - 1  # the last stop that is waited for
        assert play.targets.lock_until(latest) >= live.hour_ms(h0 + play.SPAN)
    else:
        with pytest.raises(SystemExit) as shown:
            play.first_hour(now, 2)
        later = MONDAY + 1 if hour == 0 else MONDAY + 169
        assert feeds.stamp(later) in str(shown.value)
    assert play.first_hour(now, 1) == MONDAY + hour
    assert play.first_hour(now + 1, 1) == MONDAY + hour + 1  # too little time is left


@pytest.mark.parametrize("restart", [False, True])
def test_nothing_is_bought_back_when_the_lock_ends(tmp_path, monkeypatch, restart):
    """Codex's case: D came back on Monday 01:00, as L20-4 allows. The goals are zero by then."""
    monkeypatch.setattr(play, "may_begin", lambda hour: True)
    s = Stage(tmp_path, 2, MONDAY + 165)
    assert s.plan.h0 == MONDAY + 166
    s.tick(14)
    shot(s, A, D("19.89"))
    s.tick(5)
    count = s.sent()
    if restart:  # it was off over the whole boundary
        s.to(MONDAY + 169, 20_000)
        s.start()
        s.tick(3)
        s.next()
    else:
        s.next()
        assert not s.plan.over
        s.next()
        assert "the week ended" in s.plan.over  # an hour before the lock ends
        s.next()
        s.next()
    assert "the week ended" in s.plan.over
    assert all(q == "0" for cells in s.plan.goals.values() for q in cells.values())
    assert s.held(A) == (0, 0) and s.desk.locked_until(A) <= s.fake.now()
    new = [b for b in s.fake.bodies(CREATE)[count:] if not b.get("reduceOnly")]
    assert not new


# --- T3 -------------------------------------------------------------------------------------


def at_t3(tmp_path):
    s = Stage(tmp_path).reaches("T2")
    s.tick(10)
    assert s.plan.passed
    s.to(feeds.hour_of(s.fake.now()) + 1, 20_000)
    s.moves = s.sent(STOP)
    return s


def test_nothing_is_sent_when_the_key_belongs_to_another_account(tmp_path):
    """Codex's case: the exchange module alone would have sent it."""
    s = at_t3(tmp_path)
    s.fake.uid = 999
    s.tick(6)
    assert s.sent(STOP) == s.moves and "could not be proven" in s.plan.over
    assert s.plan.marks["stage"] == "first" and s.desk.state.paused


def test_a_silent_identity_only_makes_it_wait(tmp_path):
    s = at_t3(tmp_path)
    s.exchange.proven, s.fake.faults[QUERY] = False, ["lost"] * 4
    s.tick(3)
    assert s.sent(STOP) == s.moves and not s.plan.over
    s.tick(8)
    assert s.passed()[-1] == "T3" and s.sent(STOP) == s.moves + 2


@pytest.mark.parametrize("fault", ["lost", "dropped"])
def test_the_second_change_waits_until_the_first_is_explained(tmp_path, fault):
    s = at_t3(tmp_path)
    s.fake.faults[STOP] = [fault]
    s.tick(9)
    assert s.sent(STOP) == s.moves + 1 and s.runner.link.unsure
    assert s.store.load()[1].unsure and s.runner.link.asked[B][-1][0] == s.plan.marks["price"]
    s.start()  # also when it is started again meanwhile
    s.tick(1)
    assert s.sent(STOP) == s.moves + 1
    s.tick(12)
    prices = [b["stopLoss"] for b in s.fake.bodies(STOP)[s.moves :]]
    assert len(prices) == 3 and prices[0] == prices[1] != prices[2]
    assert s.desk.state.closest[B] == D(prices[2])  # it is never moved back later
    assert s.passed()[-1] == "T3"


def test_two_first_changes_without_an_answer_end_it(tmp_path):
    s = at_t3(tmp_path)
    s.fake.faults[STOP] = ["dropped"] * 5
    s.tick(40)
    assert s.sent(STOP) == s.moves + 2 and "never answered" in s.plan.over


@pytest.mark.parametrize("fault, over", [("dropped", ""), ("lost", "did not appear")])
def test_the_second_change_is_judged_by_what_stands_there(tmp_path, fault, over):
    s = at_t3(tmp_path)
    s.fake.faults[STOP] = [None, fault]
    s.tick(45)
    assert s.sent(STOP) == s.moves + 2 and over in s.plan.over
    assert (s.passed()[-1] == "T3") is (not over)
    if not over:
        assert s.plan.done[-1]["seen"]["closer"] == "unknown"


def test_an_accepted_equal_stop_is_told_apart_from_an_unchanged_one(tmp_path):
    s = at_t3(tmp_path)
    real = s.fake.position_trading_stop
    s.fake.position_trading_stop = lambda p: {} if real(p) == 34040 else {}
    s.tick(8)
    assert s.plan.done[-1]["seen"]["same"] == "sent"


@pytest.mark.parametrize("after", [0, 1])
def test_a_refused_change_ends_it(tmp_path, after):
    s = at_t3(tmp_path)
    s.fake.faults[STOP] = [None] * after + [10001]
    s.tick(8)
    assert s.sent(STOP) == s.moves + after + 1 and "refused" in s.plan.over


def test_a_stop_that_fires_in_between_ends_it(tmp_path):
    s = at_t3(tmp_path)
    while s.plan.marks.get("stage") != "second":
        s.tick()
        assert s.sent(STOP) <= s.moves + 1
    s.fake.fire(B, D("16.7"))
    s.tick(6)
    assert s.sent(STOP) == s.moves + 1 and "a stop has fired" in s.plan.over
    assert not s.held(B)[1] and s.fake.position[A]


@pytest.mark.parametrize(
    "change",
    [
        lambda s: s.fake.trade(B, D("0.1"), "app"),
        lambda s: s.fake.price.update({B: D(1)}),
        lambda s: s.fake.stops[B].update(triggerPrice="16.9"),
        lambda s: s.fake.stops[B].update(tpslMode="Partial"),
        lambda s: setattr(s.fake, "wallet", s.fake.wallet + 1),
        lambda s: s.fake.outside.update(z=OUTSIDE),
        lambda s: s.fake.leverage.update({B: D(3)}),
        lambda s: s.fake.faults.update({QUERY: ["lost"] * 4}),
        lambda s: setattr(s, "aged", 6000),
        lambda s: setattr(s.runner, "_save", lambda granted="": False),
    ],
)
@pytest.mark.parametrize("stage", ["first", "second"])
def test_the_last_questions_come_right_before_the_change(tmp_path, change, stage):
    """What differs just before the request keeps it from leaving."""
    s = at_t3(tmp_path)
    while s.plan.marks.get("stage", "first") != stage:
        s.tick()
    s.moves = s.sent(STOP)
    real, asked = s.runner._change_stop, []

    async def later(stage):
        if not asked:
            asked.append(stage)
            change(s)
        await real(stage)

    s.runner._change_stop, before = later, None
    real_quote = s.exchange.quote

    async def quote(symbol):
        found = await real_quote(symbol)
        old = getattr(s, "aged", 0) if symbol == B else 0
        return found and dataclasses.replace(found, at=found.at - old)

    s.exchange.quote = quote
    while not asked:
        before = unsent(s)
        s.tick()
    assert s.sent(STOP) == s.moves and unsent(s) == before


def test_a_price_that_grows_old_during_the_last_questions_is_not_used(tmp_path):
    s = at_t3(tmp_path)
    before, real, fitting = unsent(s), s.exchange.identify, s.runner._fitting

    async def slow():
        s.later(6000)
        return await real()

    async def then(change):
        found = await fitting(change)
        assert found
        s.exchange.identify = slow
        return found

    s.runner._fitting = then
    s.tick()
    assert s.exchange.identify is slow and s.sent(STOP) == s.moves and unsent(s) == before


def unsent(s):
    """What must look as if nothing had been asked for."""
    link, state = s.runner.link, s.desk.state
    stage = s.plan.marks.get("stage", "first"), s.plan.marks.get("tries", 0)
    return stage, list(link.asked.get(B, [])), dict(link.unsure), state.closest.get(B)


@pytest.mark.parametrize(
    "spoil",
    [
        lambda s: s.fake.faults.update({QUERY: ["lost"] * 4}),
        lambda s: setattr(s.runner, "_save", lambda granted="": False),
    ],
)
def test_the_exceptions_of_protection_are_not_for_t3(tmp_path, spoil):
    """Codex's cases: an old proof of the account, and a file that cannot be written."""
    s = at_t3(tmp_path)
    before = unsent(s)
    spoil(s)
    s.tick(4)
    assert s.sent(STOP) == s.moves and unsent(s) == before


@pytest.mark.parametrize(
    "spoil",
    [
        lambda s: s.fake.faults.update({QUERY: ["lost"] * 20}),
        lambda s: setattr(s.runner, "_save", lambda granted="": False),
    ],
)
def test_real_protection_keeps_its_exceptions(tmp_path, spoil):
    s = running(tmp_path)
    count = s.sent(STOP)
    spoil(s)
    s.fake.stops.pop(B)
    s.tick(3)
    assert s.sent(STOP) == count + 1 and s.fake.stops[B]


# --- what stops the check -------------------------------------------------------------------


def running(tmp_path, bundle=1):
    s = Stage(tmp_path, bundle)
    s.tick(14)
    s.quiet()
    return s


OUTSIDE = dict(
    orderId="external", orderLinkId="", symbol=A, qty="1", side="Buy", orderType="Limit",
    orderStatus="New", price="1", cumExecQty="0", createType="CreateByUser",
)  # fmt: skip


@pytest.mark.parametrize(
    "change, word",
    [
        (lambda s: (setattr(s, "recording", False), s.later(1000)), "registered record"),
        (lambda s: s.fake.outside.update(z=OUTSIDE), "open order"),
        (lambda s: s.fake.outside.update(z=OUTSIDE | dict(orderLinkId="mine?")), "open order"),
        (lambda s: s.fake.trade(B, D("0.1"), "app"), "not ours"),
        (lambda s: setattr(s.runner, "others", lambda: "the Trader is back"), "Trader"),
        (lambda s: setattr(s.keep, "leaked", "x"), "sounds secret"),
    ],
)
def test_nothing_new_leaves_in_the_look_that_stops_the_check(tmp_path, change, word):
    """Codex's case: the late record was found only after the first order had left."""
    s = Stage(tmp_path)
    if word == "registered record":  # the look just before found it in time
        s.fake.clock.set(datetime.fromtimestamp(s.fake.now() / 1000 - 599.5, UTC))
        s.write_status()
        s.to(s.plan.h0, 20_000)
    change(s)
    s.tick()
    assert not s.sent() and s.plan.over.startswith("stopped") and word in s.plan.over
    s.tick(10)
    assert not s.sent() and list(s.fake.outside) in ([], ["z"])  # and nothing is cancelled


def test_a_stop_of_the_check_known_in_between_holds_the_next_order(tmp_path):
    s = Stage(tmp_path)
    real = s.exchange.holding

    async def holding(symbol):
        if s.desk.pending():  # an answer to the last questions before this very order
            s.keep.leaked = "x"
        return await real(symbol)

    s.exchange.holding = holding
    s.tick(6)
    assert not s.sent() and s.plan.over.startswith("stopped")


@pytest.mark.parametrize("again", [False, True])
@pytest.mark.parametrize("end", ["halt", "miss"])
def test_a_check_that_is_over_is_not_opened_again(tmp_path, again, end):
    """Codex's case: `unpause` after a stop sent the next orders."""
    s = Stage(tmp_path)
    s.tick()
    count = s.sent()
    getattr(s.runner, end)("stop")
    s.store.wish("unpause", s.fake.now())
    if again:
        s.start()
    s.tick(6)
    assert s.sent() == count and s.desk.state.paused
    assert any("refused" in t and "over" in t for t in s.alerts())
    s.store.wish("unpause", s.fake.now())
    s.tick(3)
    assert s.sent() == count and s.desk.state.paused
    run.leave(s.config, s.store, "finish", "", s.token())
    s.tick(60)
    assert s.runner.link.emptied and not s.fake.position  # what is there can still be given back


def test_a_stop_is_kept_before_anything_else_happens(tmp_path):
    """The program is killed right after it has decided to stop."""
    s = Stage(tmp_path)
    s.runner.halt("stop")
    s.start()
    assert s.plan.over.startswith("stopped") and s.desk.state.paused
    s.tick(6)
    assert not s.sent()


def test_a_stop_that_could_not_be_kept_whole_still_counts(tmp_path):
    """Only the plan was written, and not the pause of the desk."""
    s = Stage(tmp_path)
    s.runner._save = lambda granted="": False
    s.runner.halt("stop")
    s.start()
    assert s.desk.state.paused


def test_open_orders_that_cannot_be_read_only_hold_back_new_risk(tmp_path):
    s = Stage(tmp_path)
    real = s.fake.order_realtime
    s.fake.order_realtime = lambda p: (
        real(p) if "orderFilter" in p or "settleCoin" not in p else {"list": [{}]}
    )
    s.tick(4)
    assert not s.sent() and not s.plan.over
    s.fake.order_realtime = real
    s.tick(10)
    assert s.sent() and not s.plan.over


def silent(s):
    """Neither the account nor its key can be read, so nothing can be reduced either."""
    s.exchange.proven, s.fake.faults[QUERY] = False, ["lost"] * 999


def test_a_long_silence_of_the_account_ends_the_check(tmp_path):
    """Codex's case: the timer of a watch goes on while there is no look."""
    s = running(tmp_path)
    silent(s)
    s.tick(29)
    assert s.runner.seen is None and s.desk.state.watch and not s.plan.over
    s.tick(4)
    assert "without a proven stop" in s.plan.over


def broken(s):
    raise RuntimeError("detail")


@pytest.mark.parametrize(
    "change, word",
    [
        (lambda s: s.fake.trade(B, D("0.1"), "app"), "not ours"),
        (lambda s: setattr(s, "recording", False), "registered record"),
        (lambda s: setattr(s.runner, "others", lambda: "the Trader is back"), "Trader"),
        (lambda s: setattr(s.keep, "leaked", "x"), "sounds secret"),
        (lambda s: setattr(s.runner, "_turn", lambda: broken(s)), "RuntimeError"),
        (lambda s: setattr(s.runner, "_judge", lambda: broken(s)), "RuntimeError"),
        (lambda s: (setattr(s.fake, "uid", 9), setattr(s.exchange, "proven", False)), "proven"),
    ],
)
def test_the_check_stops_and_protection_goes_on(tmp_path, change, word):
    s = running(tmp_path)
    if "record" in word:
        s.to(s.plan.h0, 5 * 60_000)
    change(s)
    s.tick(70, 11_000)
    assert s.plan.over.startswith("stopped") and word in s.plan.over
    assert "detail" not in s.plan.over and s.desk.state.paused
    s.start()
    assert s.desk.state.paused and s.plan.over.startswith("stopped")
    if word == "RuntimeError":
        s.fake.stops.pop(A)
        s.tick(4)
        assert A in s.fake.stops
        count = s.sent()
        s.next()
        assert s.sent() == count


def test_an_unprotected_position_stops_it_and_is_reduced(tmp_path):
    s = Stage(tmp_path)
    s.fake.attach = False
    s.fake.faults[STOP] = 10001
    s.tick(60)
    assert s.plan.over.startswith("stopped") and not s.fake.position


def test_late_protection_is_not_a_pass(tmp_path):
    s = Stage(tmp_path)
    real, late = s.fake.order_realtime, s.fake.now() + 14_000
    s.fake.order_realtime = lambda p: real(p) if s.fake.now() > late else {"list": []}
    s.fake.faults[STOP] = 34040
    s.tick(20)
    assert "only after" in s.plan.over or s.plan.over.startswith("stopped")
    assert not s.passed()


def test_new_risk_ends_at_the_limits_and_a_reduction_does_not(tmp_path):
    s = running(tmp_path)
    s.plan.goals["D"][B] = "2.0"  # 40 USDT
    count = s.sent()
    s.to(feeds.hour_of(s.fake.now()) + 1, 20_000)
    s.runner._turn = lambda: None
    s.tick(4)
    assert s.sent() == count and "beyond the limits" in s.plan.over
    s.fake.price[B] = D(90)  # 45 USDT are held: no reduction is refused for that
    s.plan.goals["D"][B] = "0.2"
    s.next()
    assert s.sent() == count + 1 and s.fake.bodies(CREATE)[-1]["reduceOnly"]


def test_an_order_without_an_answer_counts_as_filled(tmp_path):
    s = running(tmp_path)  # R holds 1.0 A, D holds 0.5 B, both at 20
    for name, size, lost in (("dD-1-0-Y", "0.6", True), ("dD-1-1-Y", "0.6", False)):
        s.desk.state.orders[name] = live.Order(name, B, D(size), "add", lost=lost)
        s.desk.journal.own(name, "D")
    order = live.Send("dD-1-1-Y", B, D("0.6"), False, D(1))
    quote = live.Quote(D(20), D(20), 0)
    assert "beyond" not in s.runner._beyond(order, quote)  # 1.7 are 34 USDT
    assert "beyond" in s.runner._beyond(order, live.Quote(D(21), D(21), 0))
    s.runner.quotes[A] = live.Quote(D("35.1"), D("35.1"), 0)  # A has risen: nothing new at all
    assert "beyond" in s.runner._beyond(order, quote)


def test_only_the_two_contracts_are_ever_traded(tmp_path):
    s = running(tmp_path)
    count = len(s.fake.paths())
    assert wait(s.runner._set_stop(live.SetStop("ZUSDT", D(1)))) == ""
    assert "not a contract" in s.plan.over and len(s.fake.paths()) == count
    s.plan.over = ""
    order = live.Send("dA-1-0-ZUSDT", "ZUSDT", D(-1), True, None)
    assert "not a contract" in wait(s.runner._refusal(order, None))


def test_a_reduction_is_never_beyond_the_limits(tmp_path):
    s = running(tmp_path)
    s.runner.quotes[A] = live.Quote(D(100), D(100), 0)  # 100 USDT are held by now
    order = live.Send("dA-1-0-X", A, D("-0.1"), True, None)
    assert s.runner._beyond(order, None) == ""
    assert "beyond" in s.runner._beyond(live.Send("dD-1-0-X", A, D("0.1"), False, D(1)), None)


def test_a_pause_that_was_decided_last_is_kept(tmp_path):
    s = running(tmp_path)
    s.keep.leaked = "x"
    s.tick()
    s.start()
    assert s.desk.state.paused and s.plan.over.startswith("stopped")


def test_half_a_minute_without_a_proven_stop_stops_it(tmp_path):
    s = running(tmp_path)
    s.desk.state.watch[A] = live.Watch(s.fake.now() - play.NAKED)
    s.runner._watch_out()
    assert not s.plan.over
    s.desk.state.watch[A] = live.Watch(s.fake.now() - play.NAKED - 1)
    s.runner._watch_out()
    assert "without a proven stop" in s.plan.over


def test_a_step_waits_until_every_piece_can_be_traded(tmp_path):
    s = running(tmp_path)
    good = s.plan.goals
    assert s.runner.impossible(good) == ""
    for size, word in (("0.55", "cannot trade"), ("0.04", "cannot trade"), ("0.7", "smallest")):
        assert word in s.runner.impossible({**good, "D": {A: "0", B: size}})
    s.runner.impossible = lambda goals: "too small"
    s.fake.price[B] = D("20.8")
    s.next()
    assert s.plan.step == 0 and "T2 waits: too small" in s.alerts()[-1]


def test_the_rest_of_t4_is_neither_nothing_nor_too_much(tmp_path):
    s = Stage(tmp_path).reaches("T3")
    s.tick(10)
    assert s.plan.passed
    s.fake.price[B] = D(45)
    s.next()
    assert s.plan.now.name == "T3" and "T4 waits: 0" in "".join(s.alerts())
    s.fake.price[B] = D("20.8")
    s.next()
    assert s.passed()[-1] == "T4"


def test_a_price_that_never_suits_the_next_step_ends_it(tmp_path):
    s = running(tmp_path)
    for _ in range(play.PATIENCE + 1):
        s.next(2)
    assert "no hour suited T2" in s.plan.over


def test_an_addition_before_its_stop_is_no_pass(tmp_path):
    class Deaf(list):
        def append(self, post):
            if post[1] != STOP:
                super().append(post)

    s = running(tmp_path)
    s.keep.posts, s.fake.price[B] = Deaf(s.keep.posts), D("20.8")
    s.next()
    assert "not moved once" in s.plan.over


def test_a_missing_alert_about_the_end_is_no_pass(tmp_path):
    s = Stage(tmp_path).reaches("T7")
    s.tick(3)
    s.later(12 * 60_000)
    s.tick(3)
    s.start()
    real = s.runner.alert
    s.runner.alert = lambda t, *more: None if t.startswith(run.AGAIN) else real(t, *more)
    s.tick(150)
    assert "0 about its end" in s.plan.over


def test_a_contract_that_is_traded_after_its_stop_is_no_pass(tmp_path):
    s = running(tmp_path, 2)
    for symbol in (A, B):
        shot(s, symbol, D("19.89"))
    s.tick(5)
    s.keep.posts.append((s.fake.now(), CREATE, A, "again"))
    s.next()
    s.later(live.WINDOW)
    s.tick(3)
    assert "XUSDT: it was traded again" in s.plan.over


def test_a_missed_first_hour_ends_the_bundle(tmp_path):
    s = Stage(tmp_path)
    s.to(s.plan.h0, live.WINDOW + 1000)
    s.tick(3)
    assert "first hour" in s.plan.over and not s.sent()


def test_a_start_inside_the_first_hour_is_too_late(tmp_path):
    s = Stage(tmp_path)
    s.start()
    s.tick(6)
    assert not s.sent()  # L10 holds for a check too


# --- T6, T7 and T9 --------------------------------------------------------------------------


def test_no_other_order_leaves_while_one_has_no_answer(tmp_path):
    s = Stage(tmp_path).reaches("T6")
    count = s.sent()
    good, bad = s.fake.order_history, {"list": []}
    s.fake.order_history = lambda p: bad
    s.fake.execution_list, fills = (lambda p: bad), s.fake.execution_list
    s.tick(8)  # the stop of A moves first, then the first of the two orders leaves
    assert s.sent() == count + 1 and "lost" in s.plan.marks and not s.plan.over
    s.fake.order_history, s.fake.execution_list = good, fills
    s.tick(8)
    seen = s.plan.done[-1]["seen"]
    assert s.passed()[-1] == "T6" and seen["next_order_after_ms"] >= seen["explained_after_ms"]


def test_a_restart_that_took_too_long_is_asked_for_again(tmp_path):
    s = Stage(tmp_path).reaches("T7")
    s.tick(3)
    s.later(11 * 60_000)
    s.tick(2)
    s.later(61_000)
    s.start()
    s.tick(3)
    assert len([t for t in s.alerts() if "kill this program" in t]) == 2
    s.start()
    s.tick(2)
    assert s.plan.marks["killed"] <= play.AGAIN


@pytest.mark.parametrize(
    "close, word",
    [
        (lambda f: f.trade(A, -f.position[A], "app"), "not expected"),
        (lambda f: f.trade(B, D("0.1"), "app"), "not expected"),
        (lambda f: (f.trade(B, -f.position[B], "a"), f.trade(A, -f.position[A], "b")), "too early"),
        (lambda f: (f.trade(B, -f.position[B], "a"), f.trade(B, D("0.1"), "b")), "not expected"),
        (lambda f: f.trade(B, -f.position[B], "app", kind="BustTrade"), "not expected"),
        (lambda f: f.trade(B, -f.position[B], "app", kind="AdlTrade"), "not expected"),
        (lambda f: f.fire(B), "stop has fired"),
        (lambda f: f.trade(B, -f.position[B], "app", stop="StopLoss"), "not expected"),
    ],
)
def test_any_other_closing_by_hand_stops_the_check(t9, close, word):
    s = t9
    close(s.fake)
    s.tick(4)
    assert s.plan.over.startswith(("stopped", "incomplete: a stop")) and word in s.plan.over
    s.tick(60)
    assert not s.runner.link.emptied


def test_one_closing_may_arrive_in_parts(t9):
    s = t9
    whole = s.fake.position[B]
    s.by_hand(B, "app", -D("0.1"))
    s.fake.outside["app"] = s.fake.orders["app"]  # it is open for a moment
    s.tick(2)
    assert not s.plan.over and "first_at" not in s.plan.marks
    s.fake.trade(B, D("0.1") - whole, "app")
    s.tick(2)
    assert "first_at" not in s.plan.marks  # its own row still says that it is open
    s.fake.orders["app"] |= dict(orderStatus="Filled", cumExecQty=str(whole))
    del s.fake.outside["app"]
    s.tick(2)
    assert not s.plan.over and "first_at" in s.plan.marks


@pytest.mark.parametrize(
    "change",
    [
        dict(by="CreateByLiq"),
        dict(by="CreateByTakeOver_PassThrough"),
        dict(by="CreateByAdl_PassThrough"),
        dict(by="CreateByStopLoss"),
        dict(by="CreateByAdminClosing"),
        dict(by=""),  # nothing says where it comes from
        dict(orderType="Limit"),
        dict(stopOrderType="StopLoss"),
        dict(orderLinkId="a-name"),
        dict(qty="9"),
        dict(createdTime="1000"),
    ],
)
def test_only_one_market_order_by_hand_is_a_closing(t9, change):
    s = t9
    s.by_hand(B, "app", **change)
    s.tick(3)
    assert "not one market order by hand" in s.plan.over and s.plan.over.startswith("stopped")
    s.tick(60)
    assert not s.runner.link.emptied


def test_the_second_closing_is_proven_like_the_first(t9):
    """Codex's case the other way round: the second one is a liquidation."""
    s = t9
    s.by_hand(B, "app1")
    s.tick(3)
    s.second_notice()
    s.fake.trade(A, -s.fake.position[A], "liq", kind="BustTrade")
    s.tick(60)
    assert s.plan.over.startswith("stopped") and not s.runner.link.emptied


@pytest.mark.parametrize("which", [0, 1])
def test_a_closing_before_its_notice_does_not_count(t9, which):
    """It is seen only after the notice, but it was executed before."""
    s = t9
    if which:
        s.by_hand(B, "app1")
        s.tick(3)
        s.second_notice()
    assert len(s.plan.marks["asked"]) == which + 1
    s.by_hand((B, A)[which], "app")
    s.fake.fills[-1]["execTime"] = str(s.plan.marks["asked"][which] - 1)
    s.tick(4)
    assert "not expected" in s.plan.over and not s.runner.link.emptied


def test_a_closing_waits_until_its_origin_is_known(t9):
    s = t9
    s.by_hand(B, "app")
    row = s.fake.orders.pop("app")
    s.tick(5)
    assert not s.plan.over and not s.plan.marks["closed"]
    s.fake.orders["app"] = row  # it was only late
    s.tick(2)
    assert s.plan.marks["closed"] == [B] and not s.plan.over


@pytest.mark.parametrize(
    "change",
    [
        dict(orderType="Limit"),
        dict(symbol=A),
        dict(side="Buy"),
        dict(qty="0.1"),
        dict(orderLinkId="a-name"),
        dict(stopOrderType="TakeProfit"),
    ],
)
def test_any_other_open_order_stops_t9(t9, change):
    s = t9
    row = OUTSIDE | dict(symbol=B, side="Sell", qty=str(s.fake.position[B]), orderType="Market")
    row["stopOrderType"] = "UNKNOWN"  # as in the examples of the exchange
    s.fake.outside["z"] = row
    s.tick(2)
    assert not s.plan.over
    s.fake.outside["z"] = row | change
    s.tick()
    assert "open order" in s.plan.over


def open_closing(s, symbol, order):
    """The closing that was asked for, as it stands in the list of open orders."""
    net = s.fake.position[symbol]
    row = dict(symbol=symbol, side="Sell" if net > 0 else "Buy", qty=str(abs(net)))
    return OUTSIDE | row | dict(orderId=order, orderType="Market")


def test_one_notice_is_for_one_order_only(t9):
    """Codex's case: two open orders of the same kind were both excused."""
    s = t9
    s.fake.outside |= {o: open_closing(s, B, o) for o in "zw"}
    s.tick()
    assert "open order" in s.plan.over and s.plan.marks["ids"] == ["z"]
    assert set(s.fake.outside) == {"z", "w"}  # nothing is cancelled


@pytest.mark.parametrize("again", [False, True])
@pytest.mark.parametrize("way", ["open", "filled"])
@pytest.mark.parametrize("which", [0, 1])
def test_another_order_never_takes_the_place_of_the_first(t9, again, way, which):
    s, symbol = t9, (B, A)[which]
    if which:
        s.by_hand(B, "app1")
        s.tick(3)
        s.second_notice()
    s.fake.outside["z"] = open_closing(s, symbol, "z")
    s.tick(5)  # the same one may be seen for as long as it is open
    assert not s.plan.over and s.plan.marks["ids"][which:] == ["z"]
    del s.fake.outside["z"]
    if again:
        s.start()
    s.tick(2)
    assert not s.plan.over
    if way == "open":
        s.fake.outside["w"] = open_closing(s, symbol, "w")
    else:
        s.by_hand(symbol, "w")
    s.tick(2)
    assert s.plan.over.startswith("stopped")
    s.tick(40)
    assert not s.runner.link.emptied


def test_the_first_order_is_kept_at_once(t9):
    """The program is killed in the very look that has seen it."""
    s = t9
    s.fake.outside["z"] = open_closing(s, B, "z")

    def killed(look):
        raise KeyboardInterrupt

    s.runner._before = killed
    with pytest.raises(KeyboardInterrupt):
        s.tick()
    s.start()
    assert s.plan.marks["ids"] == ["z"]


def test_an_order_that_cannot_be_kept_is_not_excused(t9):
    s = t9
    s.fake.outside["z"] = open_closing(s, B, "z")

    def full():
        raise sqlite3.OperationalError

    s.runner._keep_plan = full
    s.tick()
    assert s.plan.over.startswith("stopped") and s.fake.stops  # and protection goes on


def finished(s, between=lambda s: None, after=lambda s: None):
    """Both closings by hand, with something else that happens after one of them."""
    s.by_hand(B, "app1")
    s.tick(3)
    between(s)
    s.tick(37)
    if not s.plan.over:
        s.second_notice()
        s.by_hand(A, "app2")
        after(s)
        s.tick(35)
    return s


def pay(s):
    """A settlement of A alone: B is closed by now. It is well above the tolerance."""
    s.fake.pay(A, D("0.003"))


@pytest.mark.parametrize(
    "event",
    [
        lambda s: None,
        lambda s: s.fake.move(D(100)),
        lambda s: s.fake.move(D(-7)),
        pay,
        lambda s: s.fake.price.update({A: D(23)}),
    ],
)
def test_what_the_account_explains_itself_does_not_keep_t9_open(t9, event):
    """Fees and results of the closings, settlements, deposits and withdrawals."""
    s = finished(t9, between=event)
    assert s.plan.over == "passed" and s.runner.link.emptied


@pytest.mark.parametrize("amount", ["100", "-100", "0.02", "-0.02"])
@pytest.mark.parametrize("when", ["between", "after"])
def test_money_that_nothing_explains_keeps_t9_from_passing(t9, amount, when):
    """Codex's case: 100 USDT more, without any record of where they come from."""
    s = finished(t9, **{when: lambda s: setattr(s.fake, "wallet", s.fake.wallet + D(amount))})
    assert "do not explain" in s.plan.over and s.plan.over.startswith("stopped")
    s.tick(60)
    assert not s.runner.link.emptied
    if when == "between":
        assert len(s.plan.marks["asked"]) == 1 and s.fake.stops[A]  # A keeps its protection


def test_money_that_changes_between_the_two_last_looks_is_noticed(t9):
    def later(s):
        s.tick(10)
        assert "empty" in s.plan.marks and not s.plan.over
        s.fake.wallet += 1

    s = finished(t9, after=later)
    s.tick(5)
    assert "do not explain" in s.plan.over and not s.runner.link.emptied


def test_a_settlement_that_is_listed_late_is_waited_for(t9):
    """The wallet has it before the log does."""
    real = t9.fake.account_transaction_log

    def between(s):
        pay(s)
        until = s.fake.now() + 15_000
        s.fake.account_transaction_log = lambda p: (
            real(p) if s.fake.now() > until else dict(real(p), list=real(p)["list"][1:])
        )

        s.tick(5)
        assert "unequal" in s.plan.marks and not s.plan.over
        s.tick(15)
        assert "unequal" not in s.plan.marks  # and the next one is waited for just as long

    s = finished(t9, between=between)
    assert s.plan.over == "passed" and s.runner.link.emptied


def test_a_settlement_that_does_not_fit_the_position_is_a_difference(t9):
    """The wallet and the log agree, but the amount is not what this position owes."""

    def between(s):
        pay(s)
        s.fake.log[-1] |= dict(funding="-1", change="-1")
        s.fake.wallet += D("0.063") - 1

    s = finished(t9, between=between)
    assert "do not explain" in s.plan.over and not s.runner.link.emptied


def test_the_two_last_looks_begin_again_after_a_difference(t9):
    def after(s):
        s.tick(15)
        assert "empty" in s.plan.marks
        s.fake.wallet += 1
        s.tick(3)
        s.fake.wallet -= 1
        s.tick(15)
        assert not s.plan.over and s.plan.marks["empty"]

    s = finished(t9, after=after)
    assert s.plan.over == "passed"


@pytest.mark.parametrize(
    "unknown",
    [
        lambda s: s.runner.link.unsure.update({A: s.fake.now() + 10**9}),
        lambda s: setattr(s.runner, "_settled", lambda: False),
    ],
)
def test_what_is_not_known_yet_keeps_t9_from_passing(t9, unknown):
    s = finished(t9, after=unknown)
    s.tick(60)
    assert not s.plan.over and not s.runner.link.emptied


def test_the_time_of_a_notice_is_kept_before_it_is_told(t9):
    s = t9
    s.by_hand(B, "app1")
    s.tick(3)
    real, kept = s.runner.alert, []

    def alert(text, *more):
        if "close XUSDT" in text:
            kept.append(len(play.load_plan(s.store).marks["asked"]))
        real(text, *more)

    s.runner.alert = alert
    s.second_notice()
    assert kept == [2]


def test_a_closing_without_a_row_ends_it(t9):
    s = t9
    s.fake.trade(B, -s.fake.position[B], "app")
    s.tick(40)
    assert s.plan.over.startswith("stopped")


def test_the_other_holding_is_still_watched_during_t9(t9):
    """Codex's case: B was closed by hand, and the stop of A is not confirmed any more."""
    s = t9
    s.by_hand(B, "app")
    s.tick(35)
    assert not s.plan.over and B in s.desk.state.watch  # B itself is explained
    s.fake.stops.pop(A)
    silent(s)
    s.tick(29)
    assert not s.plan.over
    s.tick(4)
    assert "without a proven stop" in s.plan.over


# --- beginning ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "change",
    [
        lambda f: f.trade(X, D(1), "app"),
        lambda f: setattr(f, "uid", 9),
        lambda f: setattr(f, "mode", "REGULAR_MARGIN"),
        lambda f: f.leverage.update({Y: D(3)}),
        lambda f: f.price.update({Y: D(300)}),
        lambda f: f.price.update({X: D(1)}),
        lambda f: setattr(f, "status", "PreLaunch"),
        lambda f: setattr(f, "skew", 5000),
        lambda f: f.faults.update({"/v5/market/time": "lost"}),
    ],
)
def test_a_bundle_only_begins_on_an_account_that_fits(tmp_path, change):
    s = Stage(tmp_path, start=False)
    change(s.fake)
    with pytest.raises(SystemExit):
        wait(play.prepare(s.config, s.store, s.reach(), 1, A, B))
    assert s.store.load() is None and not s.fake.paths()


def test_everything_that_was_fixed_is_read_again(tmp_path, monkeypatch):
    s = running(tmp_path)
    before = json.dumps(play.asdict(s.plan))
    s.fake.price = {A: D(21), B: D(19)}
    s.start()
    assert json.dumps(play.asdict(s.plan)) == before
    s.next()
    assert s.sent() == 2 and s.held(A)[0] == D("1.0")  # another price changes no goal
    with pytest.raises(SystemExit):
        wait(play.prepare(s.config, s.store, s.exchange, 1, A, B))
    with pytest.raises(SystemExit):
        run.Store(s.path, str(UID))
    monkeypatch.setattr(run, "code", lambda: "other")
    with pytest.raises(SystemExit, match="changed"):
        s.start()


def test_the_numbers_of_the_check_are_written_in_one_place():
    for bundle, distance in ((1, "0.2"), (2, "0.005")):
        given = play.limits(bundle)
        assert (given.leverage, given.distance) == (2, D(distance))
        assert (given.outage, given.shares, given.rest) == (None, None, None)
    assert (play.CAPITAL, play.ONE, play.BOTH) == (250, 35, 70)
    largest = [sum(map(abs, (*s.r, *(d or 0 for d in s.d)))) for s in play.STEPS[1]]
    assert max(largest) == 45


# --- what is kept ---------------------------------------------------------------------------


class Reply:
    def __init__(self, body, status=200):
        self.body, self.status = body, status

    async def request(self, *_):
        raw = self.body if isinstance(self.body, bytes) else json.dumps(self.body).encode()
        return self.status, raw


def kept(folder):
    path = folder / "answers.jsonl"
    return path.read_text("utf-8") if path.exists() else ""


def ask(folder, body, path="/v5/position/list", status=200, post=False, method="GET"):
    keep = play.Keep(Reply(body, status), folder, lambda: 5, post)
    sent = None if method == "GET" else "{}"
    wait(keep.request(method, f"https://api-demo.bybit.com{path}", {}, sent, 1))
    return keep


def test_only_named_and_harmless_answers_are_kept(tmp_path):
    good = {"retCode": 0, "result": {"list": [{"symbol": "X"}]}, "time": 1}
    ask(tmp_path, {"retCode": 0, "result": {"apiKey": "PLAIN"}}, QUERY)
    ask(tmp_path, good, "/v5/asset/anything")
    assert not kept(tmp_path)
    assert ask(tmp_path, {"retCode": 0, "result": {"list": [{"token": "PLAIN"}]}}).leaked
    ask(tmp_path, {"retCode": 10001, "retMsg": "PLAIN", "result": {"a": "PLAIN"}})
    ask(tmp_path, b"PLAIN not json")
    ask(tmp_path, {"retCode": 0, "result": {"x": "PLAIN"}}, status=500)
    assert "PLAIN" not in kept(tmp_path) and '"retCode": 10001' in kept(tmp_path)
    ask(tmp_path, good)
    assert '"symbol": "X"' in kept(tmp_path)


def test_looking_only_cannot_change_anything(tmp_path):
    with pytest.raises(play.Forbidden):
        ask(tmp_path, {}, CREATE, method="POST")
    assert not kept(tmp_path)


def test_stream_messages_are_kept_without_the_handshake(tmp_path):
    keep = play.Keep(Reply({}), tmp_path, lambda: 5, False)
    ears = play.Ears(None, keep)
    wait(ears.on_private_message({"topic": "order", "data": [{"symbol": "X"}], "id": "1"}))
    wait(ears.on_private_message({"op": "auth", "args": ["PLAIN"]}))
    assert "PLAIN" not in kept(tmp_path) and '"stream": "order"' in kept(tmp_path)
    assert ears.wake.is_set() and not keep.leaked
    wait(ears.on_private_message({"topic": "wallet", "data": [{"secret": "PLAIN"}]}))
    assert keep.leaked and "PLAIN" not in kept(tmp_path)


def test_no_secret_is_in_the_folder_of_a_bundle(tmp_path, capsys):
    s = Stage(tmp_path).reaches("T7")
    for name in (CREATE, STOP, QUERY, "/v5/position/list", "/v5/order/history"):
        s.fake.faults[name] = [10003, "lost"]
    s.next()
    s.start()
    s.tick(4)
    shown = capsys.readouterr()
    secrets = [s.fake.key, s.fake.secret, *s.fake.signed]
    assert guard.holding(tmp_path, secrets) == [] and len(s.fake.signed) > 100
    assert not any(x in shown.out + shown.err for x in secrets)
    assert '"/v5/position/list"' in kept(s.folder) and QUERY not in kept(s.folder)


def test_the_stream_can_be_cut_and_comes_back():
    now = [0]

    class Wire:
        async def send(self, data):
            pass

        async def receive(self):
            await asyncio.sleep(3600)

    class Sockets:
        @asynccontextmanager
        async def connect(self, url):
            yield Wire()

    async def day():
        sockets = play.Cuttable(Sockets(), lambda: now[0])
        with pytest.raises(ConnectionError):
            async with sockets.connect("x") as wire:
                asyncio.get_running_loop().call_later(0.01, sockets.cut, 1000)
                await wire.receive()
        with pytest.raises(ConnectionError):
            async with sockets.connect("x"):
                pass
        now[0] = 1000
        async with sockets.connect("x") as wire:
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(wire.receive(), 0.01)

    asyncio.run(day())
