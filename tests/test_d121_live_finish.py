"""Giving the demo account back, and alerts that end what they began (M2-22e, PR 3)."""

import asyncio
import sqlite3
from decimal import Decimal as D

import pytest

pytest.importorskip("numpy")
from test_d121_live_demo import (
    CREATE,
    MONDAY,
    STOP,
    STRAY,
    UID,
    X,
    Y,
    bybit,
    entered,
    live,
    loop,  # noqa: F401
    offline,  # noqa: F401
    rig,  # noqa: F401
    run,
    targets,
    wait,
    written,
)

DOWN = "the private stream is down"


def token(rig):  # noqa: F811
    return run.approval(rig.config, "run", rig.desk.state, rig.runner.link)


def ask(rig, what):  # noqa: F811
    rig.store.wish(what, 0)
    rig.tick()
    (answer,) = rig.store.db.execute("select answer from wishes order by id desc").fetchone()
    return answer


def held(rig, *also):  # noqa: F811
    """X is held by both strategies the same way; Y cancels out between them."""
    entered(rig, r={X: 0.3, Y: 0.3}, d={X: 0.2, Y: -0.3})
    assert X in rig.fake.position and Y not in rig.fake.position and rig.held(Y)[0]
    for what in also:
        assert ask(rig, what) == "done"
    return rig


# --- finish ---------------------------------------------------------------------------------


@pytest.mark.parametrize("restart", [False, True])
def test_everything_goes_and_the_account_is_proven_empty(rig, restart):  # noqa: F811
    held(rig, "pause")
    seen, before, real = [], len(rig.fake.bodies(CREATE)), rig.fake.order_create

    def create(p):
        seen.append((p.get("reduceOnly"), p["symbol"] in rig.fake.stops))
        return real(p)

    rig.fake.order_create = create
    assert ask(rig, f"finish {token(rig)}") == "accepted"
    assert rig.runner.link.finish and not rig.runner.link.emptied  # accepted is not done
    if restart:
        rig.start()
    rig.tick(8)
    assert not rig.desk.books.symbols() and not rig.fake.position and not rig.fake.stops
    assert seen == [(True, True)] and len(rig.fake.bodies(CREATE)) == before + 1
    assert not rig.runner.link.emptied  # one look is not enough
    if restart:
        rig.start()
    rig.tick(25)
    rig.quiet()
    assert rig.runner.link.emptied and rig.desk.state.paused and not rig.desk.state.clearing
    assert rig.desk.books.wallet() == rig.fake.wallet
    assert len([t for t in rig.alerts() if "can be given back" in t]) == 1
    with pytest.raises(SystemExit, match="new folder"):
        rig.start()


def test_a_wish_that_was_made_for_something_else_is_refused(rig):  # noqa: F811
    held(rig, "pause")
    good = token(rig)
    other = run.replace(rig.config, account="42")
    state, link = rig.desk.state, rig.runner.link
    wrong = {
        run.approval(other, "run", state, link),
        run.approval(rig.config, "check-1", state, link),
        run.approval(rig.config, "run", run.replace(state, campaign="x"), link),
        run.approval(rig.config, "run", state, run.replace(link, begun=link.begun + 1)),
        "",
    }
    assert len(wrong) == 5 and good not in wrong
    for given in wrong:
        assert "something else" in ask(rig, f"finish {given}".strip())
    assert not rig.desk.state.clearing and not rig.runner.link.finish


def lost(rig):  # noqa: F811
    rig.fake.faults[CREATE] = ["lost"]
    rig.fake.rates[Y, live.hour_ms(MONDAY + 2)] = D(0)
    rig.next(d={X: 0.6, Y: -0.3})
    rig.tick(3)
    assert rig.desk.pending()


def other_quantity(rig):  # noqa: F811
    rig.fake.trade(X, D("0.1"), "app")


def unpublished(rig):  # noqa: F811
    rig.next(d={X: 0.2, Y: -0.3})
    rig.tick()
    assert rig.runner.link.owed


@pytest.mark.parametrize(
    "change, word",
    [
        (lambda r: r.store.wish("unpause", 0), "not paused"),
        (lost, "an order is not over"),
        (lambda r: r.runner.link.unsure.update({X: r.fake.now()}), "a stop change"),
        (unpublished, "a settlement"),
        (lambda r: r.desk.journal.begin(X, "stop"), "an account event"),
        (other_quantity, "do not match"),
        (lambda r: setattr(r.fake, "wallet", r.fake.wallet - 1), "the wallet differ"),
        (lambda r: (setattr(r.fake, "wallet", r.fake.wallet - 1), r.tick()), "do not match"),
        (lambda r: r.desk.state.strange.update(e="?"), "do not match"),
        (lambda r: r.fake.faults.update({"/v5/position/list": "lost"}), "not compared"),
        (lambda r: r.start(), "not compared"),
    ],
)
def test_it_is_not_accepted_while_something_is_unexplained(rig, change, word):  # noqa: F811
    held(rig)
    if change is not lost:
        assert ask(rig, "pause") == "done"
        change(rig)
    else:
        lost(rig)
        assert ask(rig, "pause") == "done"
    count = len(rig.fake.bodies(CREATE))
    assert word in ask(rig, f"finish {token(rig)}")
    rig.tick(2)
    assert not (rig.desk.state.clearing or rig.runner.link.finish)
    assert len(rig.fake.bodies(CREATE)) == count


def test_a_wish_that_cannot_be_saved_was_not_accepted(rig, monkeypatch):  # noqa: F811
    held(rig, "pause")
    real = rig.store.save

    def full(state, link, granted=""):
        if granted:
            raise sqlite3.OperationalError("disk full")
        real(state, link)

    monkeypatch.setattr(rig.store, "save", full)
    count = len(rig.fake.bodies(CREATE))
    assert ask(rig, f"finish {token(rig)}") is None
    assert not (rig.desk.state.clearing or rig.runner.link.finish or rig.desk.state.clean_reason)
    rig.fake.stops.clear()
    rig.tick(3)
    assert X in rig.fake.stops and rig.fake.bodies(STOP)  # protection goes on
    assert len(rig.fake.bodies(CREATE)) == count
    monkeypatch.setattr(rig.store, "save", real)
    rig.tick(8)
    assert rig.runner.link.finish and not rig.fake.position


def test_asking_twice_and_restarting_go_on_with_the_same_one(rig):  # noqa: F811
    held(rig, "pause")
    rig.fake.faults["/v5/order/create"] = [110007, 110007]  # it takes a while
    assert ask(rig, f"finish {token(rig)}") == "accepted"
    at = rig.runner.link.finish
    assert "goes on" in ask(rig, f"finish {token(rig)}")
    rig.start()
    assert "goes on" in ask(rig, f"finish {token(rig)}")
    assert rig.runner.link.finish == at and rig.desk.state.clearing
    rig.tick(20)
    assert not rig.fake.position and len(rig.desk.journal.events) == 2  # one for X, one for Y


def test_the_pause_cannot_be_ended_any_more(rig):  # noqa: F811
    held(rig, "pause")
    assert ask(rig, f"finish {token(rig)}") == "accepted"
    assert "refused" in ask(rig, "unpause") and rig.desk.state.paused
    rig.start()
    assert "refused" in ask(rig, "unpause")
    rig.next(r={X: 0.3}, d={X: 0.4})
    rig.tick(12)
    assert "refused" in ask(rig, "unpause") and rig.desk.state.paused
    assert not rig.fake.position


def test_an_account_without_holdings_is_checked_in_the_same_way(rig):  # noqa: F811
    rig.tick()
    assert ask(rig, "pause") == "done"
    rig.fake.stops[Y] = STRAY
    assert ask(rig, f"finish {token(rig)}") == "accepted"
    rig.tick(30)
    assert not rig.runner.link.emptied  # an order of somebody is still there
    rig.fake.stops.clear()
    rig.tick(15)
    assert not rig.runner.link.emptied
    rig.fake.faults["/v5/position/list"] = ["lost"]
    rig.tick(15)
    assert not rig.runner.link.emptied  # it counts again from the start
    rig.tick(10)
    assert rig.runner.link.emptied


def test_the_program_ends_by_itself_when_the_account_is_given_back(rig, monkeypatch):  # noqa: F811
    rig.tick()
    ask(rig, "pause")
    ask(rig, f"finish {token(rig)}")
    rig.tick(3, 5000)
    rig.later(20_000)
    rig.store = run.Store(rig.path, rig.config.account)
    ended = []

    class Streams:
        def __init__(self, *_):
            pass

        async def private(self, gateway, synchronize):
            gateway.stream_state(True)
            try:
                await asyncio.sleep(3600)
            finally:
                ended.append(1)

    monkeypatch.setattr(run, "StreamRunner", Streams)
    monkeypatch.setattr(run, "connect", lambda *_: rig.reach())
    monkeypatch.setattr(run.guard, "others", lambda: "")
    monkeypatch.setattr(run.targets, "signal", lambda *_: targets.Missing("none"))
    monkeypatch.setattr(run, "QUICK", 0.01)
    monkeypatch.setattr(run, "CALM", 0.01)

    async def day():
        task = asyncio.create_task(run.serve(rig.config, rig.store))
        for _ in range(200):
            rig.later(1000)
            await asyncio.sleep(0.01)
            if task.done():
                break
        await task

    asyncio.run(day())
    assert ended == [1] and rig.store.load()[1].emptied


def test_the_command_shows_what_it_would_sell(tmp_path, rig, capsys):  # noqa: F811
    held(rig, "pause")
    store = run.Store(rig.path, str(UID))
    with pytest.raises(SystemExit) as shown:
        run.leave(rig.config, store, "finish", "", "")
    assert X in str(shown.value) and token(rig) in str(shown.value)
    with pytest.raises(SystemExit):
        run.leave(rig.config, store, "finish", token(rig), "")
    run.leave(rig.config, store, "finish", "", token(rig))
    assert [w for _, w in store.wishes(1)] == [f"finish {token(rig)}"]
    empty = run.Store(tmp_path / "e.sqlite", str(UID))
    with pytest.raises(SystemExit):
        run.leave(rig.config, empty, "finish", "", "")


# --- alerts ---------------------------------------------------------------------------------


@pytest.mark.parametrize("restart", [False, True])
def test_a_failure_that_was_told_is_also_told_to_be_over_once(rig, restart):  # noqa: F811
    rig.tick()
    rig.runner.watcher.up = False
    rig.tick(70)
    assert rig.alerts().count(DOWN) == 1
    if restart:
        rig.start()
        rig.runner.watcher.up = False
        rig.tick(3)
    assert not [t for t in rig.alerts() if t.startswith("works again")]
    rig.runner.watcher.up = True
    rig.tick(3)
    rig.start()
    rig.tick(3)
    assert [t for t in rig.alerts() if t.startswith("works again")] == [f"works again: {DOWN}"]


def test_a_short_failure_is_not_told_at_all(rig):  # noqa: F811
    rig.tick()
    rig.runner.watcher.up = False
    rig.tick(50)
    rig.runner.watcher.up = True
    rig.tick(3)
    assert not [t for t in rig.alerts() if DOWN in t]


def test_examples_go_the_same_way_and_are_marked(rig):  # noqa: F811
    entered(rig)
    before, count = live.save(rig.desk.state), len(rig.fake.paths())
    assert ask(rig, "test-alerts") == "done"
    rows = rig.store.db.execute("select text, test from alerts order by id").fetchall()
    marked = [t for t, test in rows if test]
    assert len(marked) == 3 and all(t.startswith("[시험] ") for t in marked)
    assert marked[1].endswith(DOWN) and marked[2].endswith(f"works again: {DOWN}")
    assert not [t for t, test in rows if not test and "[시험]" in t]
    assert live.save(rig.desk.state) == before and len(rig.fake.paths()) == count
    heard = []
    while (row := rig.store.untold()) is not None:
        heard.append(row[2])
        rig.store.told(row[0], 1)
    assert heard[-3:] == marked


# --- files and answers ----------------------------------------------------------------------


def test_a_check_and_the_ordinary_desk_never_share_a_file(tmp_path):
    for mine in ("run", "check-1"):
        path = tmp_path / f"{mine}.sqlite"
        run.Store(path, "1", mine)
        run.Store(path, "1", mine)
        for other in {"run", "check-1", "check-2"} - {mine}:
            with pytest.raises(SystemExit, match="something else"):
                run.Store(path, "1", other)
    assert written(tmp_path).exists() and MONDAY


def test_no_answer_to_an_order_is_ever_called_unchanged(rig):  # noqa: F811
    rig.fake.faults[CREATE] = [34040]
    rig.goal(r={X: 0.5})
    rig.tick()
    assert rig.desk.pending()[0].lost and set(rig.answers().values()) == {bybit.UNKNOWN}


def test_an_order_of_any_kind_keeps_the_account_from_being_empty(rig):  # noqa: F811
    look = wait(rig.exchange.look(rig.exchange.now()))
    assert wait(rig.runner.nothing(look))
    rig.fake.order_realtime = lambda p: {"list": [] if "orderFilter" in p else [STRAY]}
    look = wait(rig.exchange.look(rig.exchange.now()))
    assert not look.stops and not wait(rig.runner.nothing(look))


def test_a_stop_that_already_stands_there_is_no_reason_for_an_alert(rig):  # noqa: F811
    held(rig)
    rig.quiet()
    same = live.SetStop(X, D(rig.fake.stops[X]["triggerPrice"]))
    assert wait(rig.runner._set_stop(same)) == bybit.SAME
    assert not rig.runner.link.unsure and not any(bybit.SAME in t for t in rig.alerts())
