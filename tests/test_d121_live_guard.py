"""One program on the demo account, and nothing secret in what is written (M2-22e, PR 3)."""

import asyncio
import itertools
import socket
import sqlite3
import subprocess
import sys
from decimal import Decimal as D

import pytest

pytest.importorskip("numpy")
from test_d121_live_demo import (
    CREATE,
    STOP,
    Rig,
    X,
    Y,
    bybit,
    entered,
    guard,
    loop,  # noqa: F401
    offline,  # noqa: F401
    rig,  # noqa: F401
    run,
    wait,
    written,
)

GOOD = guard.Service(guard.STOPPED, guard.DISABLED)


@pytest.fixture
def handed(monkeypatch):
    """A PC on which the Trader was stopped and cannot start again."""
    found = dict.fromkeys(guard.SERVICES, GOOD)

    def service(name):
        if isinstance(found[name], Exception):
            raise found[name]
        return found[name]

    monkeypatch.setattr(guard, "service", service)
    monkeypatch.setattr(guard, "free", lambda port: port == guard.PORT)
    monkeypatch.setattr(guard, "command_lines", lambda: ["python tools/d121_live_run.py run"])
    return found


# --- one program ----------------------------------------------------------------------------


def test_the_account_has_one_program_whatever_its_folder():
    with guard.only():
        with pytest.raises(SystemExit):
            with guard.only():
                pass
        with guard.only(guard.LOCK + "x"):
            pass
    with guard.only():
        pass


def test_windows_frees_the_account_when_the_program_is_killed():
    text = (
        f"import sys, time; sys.path.insert(0, {str(guard.Path(guard.__file__).parent)!r});"
        f"import d121_live_guard as g; w = g.only({guard.LOCK!r}); w.__enter__();"
        "print('held', flush=True); time.sleep(60)"
    )
    other = subprocess.Popen([sys.executable, "-c", text], stdout=subprocess.PIPE)
    try:
        assert other.stdout.readline().strip() == b"held"
        with pytest.raises(SystemExit):
            with guard.only():
                pass
    finally:
        other.kill()
        other.communicate()
    with guard.only():
        pass


@pytest.mark.parametrize("name", guard.SERVICES)
@pytest.mark.parametrize(
    "found, word",
    [
        (guard.Service(4, "automatic"), "not stopped"),
        (guard.Service(3, guard.DISABLED), "not stopped"),
        (guard.Service(1, "manual"), "by itself"),
        (guard.Service(1, "unknown"), "by itself"),
        (OSError(), "cannot be read"),
    ],
)
def test_a_service_that_may_trade_is_named(handed, name, found, word):
    assert guard.others() == guard.programs() == ""
    handed[name] = found
    assert name in guard.others() and word in guard.others()


def test_a_trader_outside_its_service_is_found(handed, monkeypatch):
    for lines in (
        ["python -m richletsgo.app --config x"],
        ["python -m richletsgo_watchdog.service trader"],
        ["python a.py", ""],
        [],
    ):
        monkeypatch.setattr(guard, "command_lines", lambda lines=lines: lines)
        assert guard.programs()
    monkeypatch.setattr(guard, "command_lines", lambda: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        guard.programs()
    monkeypatch.setattr(guard, "free", lambda port: False)
    assert "port" in guard.others()


def test_a_listener_is_seen_without_a_connection():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        assert not guard.free(port)
    assert guard.free(port)


def test_the_real_questions_to_windows_have_answers():
    """Read only. `Schedule` exists on every Windows; nothing of ours is asked for."""
    found = guard.service("Schedule")
    assert found.state in range(1, 8) and found.start.split()[0] in guard.STARTS.values()
    with pytest.raises(OSError):
        guard.service("RichLetsGo-no-such-service")
    with pytest.raises(OSError):
        guard.state("RichLetsGo-no-such-service")


def test_unfinished_work_of_the_trader_is_counted(tmp_path):
    path = tmp_path / "trading.sqlite"
    assert guard.left_open(path) == "the Trader's file cannot be read" and not path.exists()
    db = sqlite3.connect(path)
    for name in guard.OPEN_WORK:
        db.execute(f"create table {name}(active int)")
        db.execute(f"insert into {name} values(0)")
    db.execute("create table protective_operations(phase text)")
    db.commit()
    assert guard.left_open(path) == ""
    db.execute("insert into orders values(1)")
    db.execute("insert into protective_operations values('x')")
    db.commit()
    db.close()
    assert guard.left_open(path) == "1 orders, 1 protective_operations"


@pytest.mark.parametrize("command", ["begin", "run"])
def test_nothing_starts_before_the_account_is_handed_over(tmp_path, handed, monkeypatch, command):
    path, asked = written(tmp_path), []
    monkeypatch.setattr(run, "connect", lambda *_: asked.append(1))
    handed[guard.SERVICES[0]] = guard.Service(4, "automatic")
    with pytest.raises(SystemExit, match="not handed over"):
        run.main([command, "--config", str(path)])
    handed[guard.SERVICES[0]] = GOOD
    monkeypatch.setattr(guard, "command_lines", lambda: ["python -m richletsgo.app"])
    with pytest.raises(SystemExit, match="not handed over"):
        run.main([command, "--config", str(path)])
    monkeypatch.setattr(guard, "command_lines", lambda: ["python x.py"])
    with guard.only(), pytest.raises(SystemExit, match="another program"):
        run.main([command, "--config", str(path)])
    assert not asked


# --- while it runs --------------------------------------------------------------------------


@pytest.mark.parametrize("why", ["the Trader is back", OSError("detail")])
def test_new_risk_is_paused_when_the_trader_may_be_back(rig, why):  # noqa: F811
    entered(rig)
    answer = [""]

    def others():
        if isinstance(answer[0], Exception):
            raise answer[0]
        return answer[0]

    rig.others = rig.runner.others = others
    answer[0] = why
    rig.next(d={Y: 0.3})
    rig.tick(12)
    assert len(rig.fake.bodies(CREATE)) == 1 and rig.desk.state.paused
    assert any("until you unpause" in t for t in rig.alerts())
    assert not any("detail" in t for t in rig.alerts())
    rig.fake.stops.clear()  # protection goes on all the same
    rig.tick(3)
    assert rig.fake.bodies(STOP) and X in rig.fake.stops
    rig.store.wish("unpause", 0)
    rig.tick(3)
    assert rig.desk.state.paused  # not while the Trader may be there
    answer[0] = ""
    rig.next(d={Y: 0.3})
    rig.tick(12)
    assert rig.desk.state.paused and len(rig.fake.bodies(CREATE)) == 1  # nor by itself
    rig.start()
    rig.tick()
    assert rig.desk.state.paused
    rig.store.wish("unpause", 0)
    rig.next(d={Y: 0.3})
    rig.tick(4)
    assert len(rig.fake.bodies(CREATE)) == 2
    rig.quiet()


# --- nothing secret -------------------------------------------------------------------------


def test_fields_that_sound_secret_are_never_harmless():
    assert guard.harmless({"result": {"list": [{"symbol": "X", "size": "1"}]}, "retCode": 0})
    for name in ("apiKey", "api_key", "X-BAPI-API-KEY", "secret", "sign", "X-BAPI-SIGNATURE"):
        assert not guard.harmless({"result": {"list": [{name: "x"}]}})
    assert not guard.harmless([{"authToken": 1}])
    assert "/v5/user/query-api" not in guard.KEPT


def test_a_secret_is_found_in_any_file(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "a/plain.log").write_bytes(b"..SECRET-1..")
    (tmp_path / "wide.txt").write_text("SECRET-1", "utf-16")
    (tmp_path / "good.txt").write_text("SECRET-2", "utf-8")
    assert guard.holding(tmp_path, ["SECRET-1"]) == ["a/plain.log", "wide.txt"]
    for nothing in ([], [""]):
        with pytest.raises(ValueError):
            guard.holding(tmp_path, nothing)


def test_an_unexpected_end_shows_no_text_of_the_error(capsys):
    with pytest.raises(SystemExit) as end:
        with guard.quiet():
            raise ExceptionGroup("SECRET", [RuntimeError("SECRET"), KeyError("SECRET")])
    shown = capsys.readouterr().err
    assert end.value.code == 1 and end.value.__cause__ is None
    assert "RuntimeError" in shown and "KeyError" in shown and "SECRET" not in shown


FAULTS = ("lost", "dropped", 10003, 10004, 110007)


def test_no_secret_reaches_a_file_or_the_screen(tmp_path, capsys):
    """An ordinary day and everything that can go wrong, with a key that is easy to find."""
    made = Rig.__new__(Rig)
    real = Rig.reach

    def reach(self):
        self.fake.key, self.fake.secret = "PLAIN-KEY-77", "PLAIN-SECRET-88"
        return real(self)

    Rig.reach = reach
    try:
        made.__init__(tmp_path)
        fake, repeats = made.fake, "PLAIN-KEY-77 PLAIN-SECRET-88"
        entered(made, r={X: 0.5}, d={Y: 0.3})
        paths = ("/v5/user/query-api", CREATE, STOP, "/v5/position/list")
        for fault, path in itertools.product(FAULTS, paths):
            for order in made.desk.pending():
                made.store.wish(f"absent {order.id}", 0)
            made.tick(4, 4000)
            made.next(d={Y: 0.1 if made.held(Y)[1] > D("0.2") else 0.3})
            fake.faults[path] = [fault]
            fake.stops.pop(X, None)  # the stop has to be placed again
            made.tick(6, 4000)
            assert not fake.faults[path], (fault, path)
        for name in ("position_list", "execution_list", "user_query_api", "order_realtime"):
            good = getattr(fake, name)
            for reply in ({"list": [{"size": repeats}]}, {"list": repeats}, {repeats: repeats}):
                setattr(fake, name, lambda p, reply=reply: reply)
                made.tick(2)

            def broken(p):
                raise RuntimeError(repeats)

            setattr(fake, name, broken)
            made.exchange.proven = made.exchange.proven and name != "user_query_api"
            with pytest.raises(RuntimeError):
                wait(made.runner.tick())
            asyncio.run(once(made))
            setattr(fake, name, good)
        made.start()
        made.tick(3)
    finally:
        Rig.reach = real
    shown = capsys.readouterr()
    secrets = [fake.key, fake.secret, *fake.signed]
    assert len(fake.signed) > 100 and any("a look failed" in t for t in made.alerts())
    assert guard.holding(tmp_path, secrets) == []
    assert not any(s in shown.out + shown.err for s in secrets)


async def once(made):
    """One round of the loop that has to outlive an error."""
    task = asyncio.create_task(run.watch(made.runner))
    while not made.alerts() or "a look failed" not in made.alerts()[-1]:
        await asyncio.sleep(0)
    task.cancel()


def test_answers_with_foreign_text_are_named_by_kind_only():
    assert bybit.why(bybit.Odd("a side is missing")) == "a side is missing"
    assert bybit.why(ValueError("PLAIN")) == "ValueError"
    with pytest.raises(bybit.Odd):
        bybit.number("NaN")
