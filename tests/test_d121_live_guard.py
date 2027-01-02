"""One program on the demo account, and nothing secret in what is written (M2-22e, PR 3)."""

import asyncio
import hashlib
import itertools
import json
import socket
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

pytest.importorskip("numpy")
import test_oms as oms
from test_d121_demo_check import check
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

from richletsgo.domain import (
    Environment,
    ExecutionEvent,
    OrderState,
    Price,
    Qty,
    StrategyId,
    Symbol,
)
from richletsgo.portfolio.models import StrategyBook
from richletsgo.risk.equity import AccountSnapshot, EquityTracker
from richletsgo.storage.codec import encode
from richletsgo.storage.contracts import FillRecord, FillStatus
from richletsgo.storage.sqlite import SqliteDatabase
from richletsgo.strategy.models import S1State, Trend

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


# --- what the Trader has left ------------------------------------------------------------------

AT = datetime(2026, 12, 27, 9, 7, 12, tzinfo=UTC)
FILL = ExecutionEvent(
    "fill-1",
    None,
    "order-1",
    Symbol.BTCUSDT,
    Qty(D("-3.007")),
    Price(D("49689.4")),
    D(29),
    AT,
    True,
)
NOTED = guard.Outside(
    "fill-1", "order-1", "BTCUSDT", D("-3.007"), D("49689.4"), 1798362432000
)  # fmt: skip


def command(name, state):
    return json.dumps(dict(request_id=name, source="web", state=state, command="pause"))


ACCOUNT = AccountSnapshot(AT, D(1), D(0))
HOUR = "2026-12-27T09:00:00+00:00"
ZERO = '{"S1": "0", "S2": "0"}'
NORMAL = {
    "reconciliation:BTCUSDT": AT.isoformat(),
    f"boundary_checkpoint:{HOUR}:fills": "true",
    f"boundary_input:{HOUR}": encode(
        {"at": datetime.fromisoformat(HOUR), "bars": (), "available": ()}
    ),
    f"boundary_input:{HOUR}:account": encode((ACCOUNT, ())),
    f"boundary_output:{HOUR}": encode(()),
    f"position_snapshot:{HOUR}:BTCUSDT": ZERO,
    "position_delta:fill-0": ZERO,
    "daily_strategy_baseline": ZERO,
    "config_version:" + hashlib.sha256(b"{}").hexdigest(): "{}",
    "strategy_state:BTCUSDT": encode(S1State(Symbol.BTCUSDT, Trend.FLAT, None, None)),
    "live_trade_ledger": encode(((), frozenset(), {}, frozenset())),
    "telegram_cursor:owner": "demo:demo-account:1:",
    "telegram_cursor:demo:demo-account:1:updates": '{"offset": 1}',
    "telegram_batch:demo:demo-account:1:warnings": '{"episodes": [], "pending": []}',
    "telegram_batch:demo:demo-account:1:pause_transitions": "[]",
    "trader:last_boundary": HOUR,
    "pauses": "[]",
    "pause_revision": "3",
    "equity_tracker": encode(EquityTracker.open(ACCOUNT).state),
    "command:1": command("1", "completed"),
    "notification:1:completed": command("1", "completed"),
    "command_identity:" + encode(("web", "1")): "1",
}


class File:
    """The Trader's real file, filled through its own code."""

    def __init__(self, folder):
        self.path, self.journal = folder / "trading.sqlite", folder / "journal"
        self.journal.mkdir()
        (self.journal / "journal-00000001.jsonl").touch()
        self.db = SqliteDatabase(self.path, "demo-account", Environment.DEMO, now=lambda: AT)
        asyncio.run(self.db.migrate())
        self.keep(**NORMAL)
        self.add(FILL)

    def change(self, work):
        async def inner():
            async with self.db.unit_of_work() as u:
                work(u)
                await u.commit()

        asyncio.run(inner())

    def keep(self, **records):
        self.change(lambda u: [u.recovery.put(k, v) for k, v in records.items()])

    def add(self, event, status=FillStatus.PENDING_ATTRIBUTION):
        self.change(lambda u: u.fills.add(FillRecord(event, status, None, None)))

    def sql(self, text, *values):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute(text, values)
            db.commit()

    def left(self, *noted, account="demo-account"):
        return guard.left_open(
            self.path, self.journal, guard.Trader(account, frozenset(noted or (NOTED,)))
        )


@pytest.fixture
def trader(tmp_path):
    return File(tmp_path)


def test_normal_history_and_the_noted_fill_are_not_work(trader):
    assert trader.left() == ""
    before = trader.path.read_bytes()
    assert trader.left() == "" and trader.path.read_bytes() == before


@pytest.mark.parametrize(
    "key",
    [
        "journal:op:requested",
        "journal:op:result",
        "trail:order:100",
        "replacement:action",
        "d90:op",
        "outcome:op",
        "unknown:order",
        "unbooked:order",
        "action_result:x",
        "something_new:x",
        "something_new",
    ],
)
def test_a_record_of_an_order_or_an_unknown_one_is_work(trader, key):
    trader.sql("insert into recovery_active values('demo-account', ?, '\"{}\"', 0, 1)", encode(key))
    assert trader.left() == f"1 recovery {key.partition(':')[0]}"


GAP = {"history_gap:BTCUSDT": "unresolved"}


def raw(trader, key, text):
    """A row as it lies in the file, whether or not the Trader's code would write it."""
    trader.sql("delete from recovery_active where key = ?", encode(key))
    trader.sql("insert into recovery_active values('demo-account', ?, ?, 0, 1)", encode(key), text)


@pytest.mark.parametrize(
    "key, value",
    [
        ("history_gap", "not-known"),  # the two that Codex got through
        ("trader:unknown_repair", "unknown"),
        ("history_gap", "unresolved"),
        ("history_gap:", "unresolved"),
        ("history_gap:NOSUCHUSDT", "unresolved"),
        ("history_gap:BTCUSDT:x", "unresolved"),
        ("history_gap:BTCUSDT", "resolved"),
        ("history_gap:BTCUSDT", ""),
        ("trader", HOUR),
        ("trader:last_boundary:x", HOUR),
        ("pauses:x", "[]"),
        ("pause_revision:1", "3"),
        ("equity_tracker:x", NORMAL["equity_tracker"]),
        ("reconciliation", HOUR),
        ("reconciliation:NOSUCHUSDT", HOUR),
        (f"position_snapshot:{HOUR}", ZERO),
        ("position_snapshot:2026-12-40T09:00:00+00:00:BTCUSDT", ZERO),
        (f"boundary_checkpoint:{HOUR}:repair", "true"),
        ("boundary_output:x", encode(())),
        ("telegram_cursor:demo:repair", "{}"),
        ("command:2", command("1", "completed")),
        ("command_identity:x", "1"),
    ],
)
def test_a_name_or_a_value_that_the_trader_never_writes_is_refused(trader, key, value):
    raw(trader, key, encode(value))
    assert trader.left() == f"1 recovery {key.partition(':')[0]}"


@pytest.mark.parametrize("key", [*NORMAL, *GAP])
def test_every_record_has_to_be_readable(trader, key):
    for value in ("", "{", '{"state": "completed"}', '{"type": "Nothing", "fields": {}}'):
        raw(trader, key, encode(value))
        assert trader.left() == f"1 recovery {key.partition(':')[0]}", value
    for broken in ("3", "null", '{"tuple": 3}', '{"type": "Nothing", "fields": {}}'):
        raw(trader, key, broken)  # the row itself; SQLite only sees to it that it is JSON
        assert trader.left() == "the Trader's file cannot be understood"


@pytest.mark.parametrize(
    "key, value",
    [
        ("trader:last_boundary", "2026-12-27T09:00:00"),
        ("reconciliation:BTCUSDT", "2026-12-27T09:00:00+09:00"),
        ("position_delta:fill-0", '{"S1": "0"}'),
        ("position_delta:fill-0", '{"S1": "0", "S2": "NaN"}'),
        ("pauses", "{}"),
        ("pauses", '[{"kind": "x"}]'),
        ("equity_tracker", encode(ACCOUNT)),
        ("strategy_state:ETHUSDT", NORMAL["strategy_state:BTCUSDT"]),
        ("config_version:" + "0" * 64, "{}"),
        ("notification:1:rejected", command("1", "completed")),
    ],
)
def test_a_readable_value_of_another_kind_is_refused(trader, key, value):
    raw(trader, key, encode(value))
    assert trader.left() == f"1 recovery {key.partition(':')[0]}"


@pytest.mark.parametrize("state", ["accepted", "pending", "confirming", "x"])
def test_a_command_that_still_runs_is_work(trader, state):
    trader.keep(**{"command:2": command("2", state)})
    assert trader.left() == "1 recovery command"


@pytest.mark.parametrize(
    "state, open_",
    [(OrderState.UNKNOWN, True), (OrderState.OPEN, True), (OrderState.CANCELLED, False)],
)
def test_an_order_without_an_end_is_work(trader, state, open_):
    trader.change(lambda u: u.orders.put(replace(oms.order(), state=state)))
    assert trader.left() == ("1 orders" if open_ else "")


def test_a_gap_in_the_history_means_nothing_only_without_orders(trader):
    trader.keep(**GAP, **{"history_gap:ETHUSDT": "unresolved"})
    assert trader.left() == ""
    trader.change(lambda u: u.orders.put(replace(oms.order(), state=OrderState.CANCELLED)))
    assert trader.left() == "2 recovery history_gap"


@pytest.mark.parametrize("table", (*guard.ANY_ROW, *guard.OPEN_ROW))
def test_every_kind_of_work_is_looked_for(trader, table):
    with closing(sqlite3.connect(trader.path)) as db:
        names = [(r[1], r[2]) for r in db.execute(f"pragma table_info({table})")]
    row = {n: "{}" if n == "payload" else 1 if kind == "INTEGER" else "x" for n, kind in names}
    marks = ",".join("?" * len(row))
    trader.sql(f"insert into {table}({','.join(row)}) values({marks})", *row.values())
    assert trader.left() == f"1 {table}"


def test_a_holding_in_the_books_is_work_and_a_flat_book_is_not(trader):
    flat = StrategyBook(StrategyId.S1, Symbol.BTCUSDT)
    trader.change(lambda u: u.portfolio.put_book(flat))
    assert trader.left() == ""
    trader.change(lambda u: u.portfolio.put_book(replace(flat, qty=D(1), avg_price=D(5))))
    assert "1 books" in trader.left()


@pytest.mark.parametrize(
    "change",
    [
        {"exec_id": "fill-2"},
        {"exchange_order_id": "order-2"},
        {"symbol": Symbol.ETHUSDT},
        {"qty": Qty(D("3.007"))},
        {"qty": Qty(D("-3.006"))},
        {"price": Price(D("49689.5"))},
        {"exec_time": AT + timedelta(milliseconds=1)},
        {"order_link_id": oms.order().order_link_id},
    ],
)
def test_one_fill_is_not_as_good_as_another(trader, change):
    other = replace(FILL, **change)
    trader.sql("delete from fills")
    assert "0 fills without an owner" in trader.left()
    trader.add(other)
    found = trader.left()
    assert "1 fills without an owner" in found and "fill-" not in found and "order-" not in found
    trader.sql("delete from fills")
    trader.add(FILL)
    assert trader.left() == ""
    if "exec_id" not in change:
        other = replace(other, exec_id="fill-3")
    trader.add(other, FillStatus.EXTERNAL)
    assert "2 fills without an owner" in trader.left()


def test_no_fill_is_expected_when_none_was_noted(trader):
    found = guard.left_open(trader.path, trader.journal, guard.Trader("demo-account", frozenset()))
    assert "1 fills without an owner" in found


def test_what_cannot_be_read_or_belongs_elsewhere_is_refused(trader, tmp_path):
    assert trader.left(account="other") == "the file of another account"
    trader.sql("update meta set value = 'live' where key = 'environment'")
    assert trader.left() == "the file of another account"
    trader.sql("update meta set value = 'demo' where key = 'environment'")
    trader.sql("insert into schema_version values(99, 0)")
    assert trader.left() == "another version of the Trader's file"
    trader.sql("delete from schema_version where version = 99")
    assert trader.left() == ""
    for text in ('"x"', "5", '{"type": "Nothing", "fields": {}}', '{"decimal": "x"}'):
        trader.sql("update fills set payload = ?", text)
        assert trader.left() == "the Trader's file cannot be understood"
    missing = tmp_path / "no.sqlite"
    noted = guard.Trader("demo-account", frozenset({NOTED}))
    assert guard.left_open(missing, trader.journal, noted) == "the Trader's file cannot be read"
    assert not missing.exists()
    missing.write_bytes(b"not a database" * 100)
    assert guard.left_open(missing, trader.journal, noted) == "the Trader's file cannot be read"


def test_the_protection_journal_counts_as_well(trader):
    (trader.journal / "archive").mkdir()
    assert trader.left() == ""
    (trader.journal / "journal-00000002.jsonl").write_text("{}\n")
    assert trader.left() == "records in the protection journal"
    (trader.journal / "journal-00000002.jsonl").unlink()
    (trader.journal / "JOURNAL_UNCERTAIN").touch()
    assert trader.left() == "records in the protection journal"
    noted = guard.Trader("demo-account", frozenset({NOTED}))
    assert "cannot be read" in guard.left_open(trader.path, trader.path / "no", noted)


def test_the_check_reads_these_files_through_its_configuration(trader, tmp_path):
    noted = dict(
        execution="fill-1", order="order-1", symbol="BTCUSDT", quantity="-3.007",
        price="49689.40", at=1798362432000,
    )  # fmt: skip
    body = dict(
        account="7", telegram_chat=None, data="data", trader_db="trading.sqlite",
        trader_journal="journal", trader={"account": "demo-account", "fills": [noted]}, status="s",
    )  # fmt: skip
    path = tmp_path / "check-config.json"
    path.write_text(json.dumps(body), "utf-8")
    assert check.unfinished_trader(check.read_settings(path)) == ""
    body["trader"]["fills"] = []
    path.write_text(json.dumps(body), "utf-8")
    assert "1 fills" in check.unfinished_trader(check.read_settings(path))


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
