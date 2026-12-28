"""The verdict of D121 on a pretend record of two weeks. No network and no real prices."""

import hashlib
import json
import math
import shutil
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

np = pytest.importorskip("numpy")
import test_d121_record as t  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
try:
    import d121_verdict as v
finally:
    sys.path.pop(0)

feeds, record, rules = t.feeds, t.record, t.rules
FIRST = t.START + 1
LAST = FIRST + 2 * 168


@pytest.fixture(scope="module", autouse=True)
def short():
    """The recorder's small world for the whole file, and a campaign of two weeks."""
    with pytest.MonkeyPatch.context() as patch:
        t.shortened(patch)
        patch.setattr(v, "HOURS", 2 * 168)
        patch.setattr(v, "NEEDED", {"R": 2, "D": 2})
        yield


def recorded(folder, hours, change=lambda market: None, mode="registered"):
    """The files a recorder leaves behind that looked at these hours."""
    folder.mkdir(exist_ok=True)
    market = t.Exchange()
    change(market)
    listed = t.contracts(market)
    store = feeds.Store(":memory:")  # moved to files at the end: thousands of commits are slow
    books = [record.Book(":memory:", n) for n in ("base", "small")]
    campaign = "abc" if mode == "registered" else ""
    record.connect(
        store, books, feeds.Identity(mode, campaign, t.START, feeds.pool_hash(listed), "one")
    )
    runner = record.Runner(
        feeds.Feed(store, listed, market, market.clock), market.history(), *books
    )
    for hour in hours:
        market.hour = hour
        runner.tick()
    for file in (store, *books):
        out = sqlite3.connect(folder / f"{file.role}.sqlite")
        file.db.backup(out)
        out.close()
    return market


@pytest.fixture(scope="module")
def finished(tmp_path_factory):
    folder = tmp_path_factory.mktemp("finished")
    recorded(folder, [t.START + 60, LAST + 3])
    return folder


@pytest.fixture
def folder(finished, tmp_path):
    return Path(shutil.copytree(finished, tmp_path / "copy"))


def case(folder, hour=LAST + 3):
    market = t.Exchange()
    clock = feeds.ORIGIN + hour * feeds.HOUR_MS + 5 * 60_000
    return v.Case(*v.snapshot(folder), t.contracts(market), market.history(), lambda: clock)


def change(folder, file, query, *values):
    db = sqlite3.connect(folder / f"{file}.sqlite")
    with db:
        assert db.execute(query, values).rowcount
    db.close()


def edit(folder, hour, stage, work):
    """Change one kept step of the ledger."""
    db = sqlite3.connect(folder / "base.sqlite")
    (body,) = db.execute(
        "select body from hours where hour = ? and stage = ?", (hour, stage)
    ).fetchone()
    db.close()
    row = json.loads(body)
    work(row)
    change(
        folder,
        "base",
        "update hours set body = ? where hour = ? and stage = ?",
        json.dumps(row),
        hour,
        stage,
    )


def command(monkeypatch, folder, ms, *words):
    """The command line at a moment, with the pretend record in the place of the real one."""
    market = t.Exchange()
    db = sqlite3.connect(folder / "inputs.sqlite")
    with db:
        db.execute("insert or ignore into campaign values(0, 'abc', 0, 0)")
    db.close()
    monkeypatch.setattr(v, "time", SimpleNamespace(time_ns=lambda: ms * 1_000_000))
    monkeypatch.setattr(record, "check_code", lambda commit: None)
    monkeypatch.setattr(feeds, "load_contracts", lambda path: t.contracts(market))
    monkeypatch.setattr(t.rec, "load_history", lambda path: market.history())
    monkeypatch.setattr(v, "reviewed", lambda: "tool")
    monkeypatch.setattr(sys, "argv", ["d121_verdict", "--folder", str(folder), *words])
    v.main()


# --- the numbers ----------------------------------------------------------------------------


def test_the_verdict_equals_the_independent_calculation(finished):
    result = v.verdict(case(finished))
    past, weeks, _, _, confidence = t.checked(t.Exchange())
    expected = t.replay.replay(past, weeks, LAST, confidence)
    assert result["equity_closed"] == pytest.approx(expected["values"][-1], abs=1e-12)
    assert result["largest_fall"] == pytest.approx(expected["mdd"], abs=1e-12)
    assert result["yearly_return"] == pytest.approx(
        t.replay.yearly(expected["values"][-1], LAST - FIRST), rel=1e-9
    )
    assert result["equity_closed"] < result["equity"]  # the closing is paid for
    assert (result["from"], result["to"]) == (feeds.stamp(FIRST), feeds.stamp(LAST))
    assert result["held_weeks"] == {"R": [1, 2], "D": [1, 2]}
    assert v.verdict(case(finished)) == result == json.loads(json.dumps(result))


def test_what_the_record_does_after_the_end_changes_nothing(finished, tmp_path):
    recorded(tmp_path / "later", [t.START + 60, LAST + 120])
    assert v.verdict(case(tmp_path / "later", LAST + 120)) == v.verdict(case(finished))


def test_the_limits_themselves_pass_and_less_does_not(finished, monkeypatch):
    done = v.verdict(case(finished))

    def judged(least, most):
        monkeypatch.setattr(v, "MIN_RETURN", least)
        monkeypatch.setattr(v, "MAX_FALL", most)
        found = v.verdict(case(finished))
        return found["verdict"], len(found["reasons"])

    gain, fall = done["yearly_return"], done["largest_fall"]
    assert judged(gain, fall) == ("PASS", 0)
    assert judged(math.nextafter(gain, 9e9), fall) == ("FAIL", 1)
    assert judged(gain, math.nextafter(fall, 0)) == ("FAIL", 1)
    assert judged(9e9, 0.0) == ("FAIL", 2)


def test_the_real_limits_are_the_agreed_ones():
    text = (Path(v.__file__)).read_text("utf-8")
    assert (v.MIN_RETURN, v.MAX_FALL, v.YEAR) == (0.15, 0.20, 8766)
    assert 'NEEDED = {"R": 13, "D": 4}' in text and record.JUDGED * record.WEEK == 4368


def test_the_cost_of_closing_counts_for_the_fall(finished):
    c = case(finished)
    account = rules.Account.load(c.row(LAST, "settled")["account"])
    account.drawdown.deepest, account.drawdown.peak = 0.0, account.equity
    c.rows[LAST, "settled"] = json.dumps({"account": account.dump(), "ledgers": {}})
    c.recompute = lambda: setattr(c, "again", c.rows)
    c.held = lambda: {"R": [1, 2], "D": [1, 2]}
    result = v.verdict(c)
    assert result["largest_fall"] == 1 - result["equity_closed"] / result["equity"] > 0


# --- weeks with a holding -------------------------------------------------------------------


def test_weeks_are_counted_per_strategy_and_only_for_confirmed_hours(finished):
    c = case(finished)
    for hour in range(FIRST, LAST):
        row = c.row(hour, "traded")
        for name in "RD":  # R only in the last hour of week 1, D only in the first of week 2
            if hour != {"R": FIRST + 167, "D": FIRST + 168}[name]:
                row["ledgers"][name]["quantity"] = {}
            else:
                row["ledgers"][name]["quantity"] = {"BTCUSDT": -0.001}
        c.rows[hour, "traded"] = json.dumps(row)
    assert c.held() == {"R": [1], "D": [2]}
    del c.rows[FIRST + 168, "settled"]  # R's hour is no longer confirmed
    assert c.held() == {"R": [], "D": [2]}


@pytest.mark.parametrize(("share", "weeks"), [(0.9e-9, []), (1.1e-9, [1])])
def test_the_rest_of_cancelled_signals_is_no_holding(finished, share, weeks):
    c = case(finished)
    price = c.feed.bar("BTCUSDT", FIRST)[0]
    for hour in range(FIRST, LAST):
        row = c.row(hour, "traded")
        row["ledgers"]["D"]["quantity"] = {}
        if hour == FIRST:
            row["ledgers"]["D"]["quantity"] = {
                "BTCUSDT": -share * row["ledgers"]["D"]["equity"] / price
            }
        c.rows[hour, "traded"] = json.dumps(row)
    assert c.held()["D"] == weeks


@pytest.mark.parametrize("few", ["R", "D"])
def test_too_few_weeks_are_undecided_however_good_the_result(finished, monkeypatch, few):
    monkeypatch.setattr(v, "NEEDED", {"R": 2, "D": 2} | {few: 3})
    monkeypatch.setattr(v, "MIN_RETURN", -1)
    monkeypatch.setattr(v, "MAX_FALL", 1)
    result = v.verdict(case(finished))
    assert result["verdict"] == "UNDECIDED" and result["reasons"] == [f"{few} held in 2 weeks of 3"]
    assert "yearly_return" not in result


# --- when there is no verdict ---------------------------------------------------------------


def test_no_verdict_before_the_last_hour_has_closed(tmp_path):
    recorded(tmp_path, [LAST - 1])
    with pytest.raises(v.NotYet, match="needed"):
        v.verdict(case(tmp_path, LAST - 1))
    shutil.rmtree(tmp_path)
    recorded(tmp_path, [LAST])  # settled at an open that is not kept yet
    with pytest.raises(v.NotYet, match="open until"):
        v.verdict(case(tmp_path, LAST))
    with pytest.raises(v.NotYet, match="no bar"):  # the hour is over, its price was not fetched
        v.verdict(case(tmp_path, LAST + 1))
    shutil.rmtree(tmp_path)
    recorded(tmp_path, [LAST + 1])
    assert v.verdict(case(tmp_path, LAST + 1))["verdict"] in ("PASS", "FAIL")


@pytest.mark.parametrize(
    ("cash_from", "least", "expected"),
    [(t.START + 168, 1, ("PASS", "FAIL")), (t.START, 2, ("UNDECIDED",))],
)
def test_a_record_in_cash_waits_for_the_last_hour_too(
    tmp_path, monkeypatch, cash_from, least, expected
):
    """Nothing is left to close, so no missing price would hold the verdict back."""
    decide, exposures = record.decide, t.rec.exposures

    def no_picks(feed, monday, btc):
        return decide(feed, monday, btc) | ({"weights": {}} if monday >= cash_from else {})

    def no_signals(*words):
        out = exposures(*words)
        out[cash_from + record.SHIFT :] = 0
        return out

    monkeypatch.setattr(record, "decide", no_picks)
    monkeypatch.setattr(t.rec, "exposures", no_signals)
    monkeypatch.setattr(v, "NEEDED", {"R": least, "D": least})
    recorded(tmp_path, [t.START + 60, LAST])
    db = sqlite3.connect(tmp_path / "inputs.sqlite")
    assert db.execute("select max(hour) from bars").fetchone()[0] == LAST - 1
    db.close()
    ready = feeds.ORIGIN + (LAST + 1) * feeds.HOUR_MS
    for early in (LAST * feeds.HOUR_MS + feeds.ORIGIN + 5 * 60_000, ready - 1):
        with pytest.raises(SystemExit, match=f"open until {feeds.stamp(LAST + 1)}"):
            command(monkeypatch, tmp_path, early, "--judge")
        assert not (tmp_path / "verdict.json").exists()
    command(monkeypatch, tmp_path, ready, "--judge")
    kept = json.loads((tmp_path / "verdict.json").read_text("utf-8"))["result"]
    assert kept["verdict"] in expected


def test_lost_money_is_named_and_left_to_people(tmp_path, monkeypatch):
    check = rules.Ledger.check

    def ruined(ledger):
        if ledger.hour >= t.START + 90:
            raise rules.Hold("a ledger has no money left")
        return check(ledger)

    monkeypatch.setattr(rules.Ledger, "check", ruined)
    recorded(tmp_path, [t.START + 60, LAST + 3])
    at = feeds.ORIGIN + (LAST + 3) * feeds.HOUR_MS
    with pytest.raises(SystemExit, match="Run without --judge"):
        command(monkeypatch, tmp_path, at, "--judge")
    assert not (tmp_path / "verdict.json").exists()
    assert v.progress(case(tmp_path))["problem"] == "a ledger has no money left"


def test_before_the_start_there_is_only_a_plan(tmp_path):
    recorded(tmp_path, [t.START - 5])
    c = case(tmp_path, t.START - 5)
    shown = v.progress(c)
    assert (shown["hours"], shown["settled"], shown["problem"]) == (0, None, None)
    with pytest.raises(v.NotYet, match="not started"):
        v.verdict(c)


def quiet(market):
    """Too few traded contracts from the second decision on."""
    market.turnover[:, 8:] = 2.2e5
    market.turnover[t.START : t.START + 168, 8:] = 1000.0


def test_a_real_shortage_is_undecided_at_once(tmp_path):
    recorded(tmp_path, [t.START + 60, t.START + 180], quiet)
    result = v.verdict(case(tmp_path, t.START + 180))
    assert result["verdict"] == "UNDECIDED"
    assert feeds.stamp(t.START + 169) in result["reasons"][0] and "eligible" in result["reasons"][0]
    shown = v.progress(case(tmp_path, t.START + 180))
    assert shown["problem"] is None and shown["held weeks"]["R"] == 1
    # a shortage that the prices do not show is not believed
    row = json.dumps({"hour": t.START + 168, "shortage": "only 3 contracts are eligible"})
    change(tmp_path, "inputs", "update weeks set body = ? where hour = ?", row, t.START + 168)
    with pytest.raises(v.NotYet, match="decision"):
        v.verdict(case(tmp_path, t.START + 180))


def test_a_shortage_in_the_decision_after_the_last_week_does_not_matter(tmp_path):
    def later(market):
        market.turnover[:, 8:] = 2.2e5
        market.turnover[LAST - 100 : LAST, 8:] = 10.0

    recorded(tmp_path, [LAST - 50, LAST + 3], later)
    db = sqlite3.connect(tmp_path / "base.sqlite")
    assert db.execute("select hour from hours where stage = 'ended'").fetchall() == [(LAST,)]
    db.close()
    assert v.verdict(case(tmp_path))["verdict"] in ("PASS", "FAIL")


# --- the record has to follow from its inputs -----------------------------------------------


def grown(key):
    def work(row):
        row[key] = row[key] * (1 + 1e-15) + 1e-15

    return work


def test_a_changed_ledger_is_not_judged(folder):
    edit(folder, FIRST + 100, "traded", grown("equity"))
    with pytest.raises(v.NotYet, match="traded at 2022-03-25T05:00Z came out differently"):
        v.verdict(case(folder))
    shown = v.progress(case(folder))
    assert shown["recomputed"] == "no" and "came out differently" in shown["problem"]


def test_a_changed_last_account_is_not_judged(folder):
    edit(folder, LAST, "settled", lambda row: row["account"]["strength"].update(equity=9.0))
    with pytest.raises(v.NotYet, match="settled at"):
        v.verdict(case(folder))


@pytest.mark.parametrize("stage", ["settled", "traded"])
def test_a_missing_step_is_not_judged(folder, stage):
    change(folder, "base", "delete from hours where hour = ? and stage = ?", FIRST + 50, stage)
    with pytest.raises(v.NotYet):
        v.verdict(case(folder))


def test_every_step_and_every_monday_account_is_required(finished):
    for spoil in ("step", "account"):
        c = case(finished)
        if spoil == "step":
            del c.rows[FIRST + 7, "traded"]
        else:
            row = c.row(FIRST + 168, "settled")
            del row["account"]
            c.rows[FIRST + 168, "settled"] = json.dumps(row)
        with pytest.raises(v.NotYet, match="missing" if spoil == "step" else "no account"):
            v.complete(c)
    v.complete(case(finished))


def test_changed_prices_decisions_or_weights_are_found(finished, tmp_path):
    monday = t.START + 168
    held = json.loads(
        sqlite3.connect(finished / "inputs.sqlite")
        .execute("select body from weeks where hour = ?", (monday,))
        .fetchone()[0]
    )
    swapped = held | {"top": [held["top"][1], held["top"][0], *held["top"][2:]]}
    moved = held | {"btc": held["btc"] | {"average": held["btc"]["average"] * (1 + 1e-9)}}
    coin = next(iter(held["weights"]))
    for i, (what, query, *values) in enumerate(
        [
            (
                "came out",
                "update bars set open = open * 1.0001 where symbol = ? and hour = ?",
                coin,
                monday + 5,
            ),
            ("decision", "update weeks set body = ? where hour = ?", json.dumps(swapped), monday),
            ("decision", "update weeks set body = ? where hour = ?", json.dumps(moved), monday),
            (
                "decision",
                "update bars set turnover = turnover * 1.001 where symbol = ? and hour = ?",
                held["top"][-1],
                monday - 9,
            ),
            ("end", "delete from bars where symbol = ? and hour = ?", coin, monday + 5),
        ]
    ):
        folder = Path(shutil.copytree(finished, tmp_path / str(i)))
        change(folder, "inputs", query, *values)
        with pytest.raises(v.NotYet, match=what):
            v.verdict(case(folder))


def test_weights_the_ledger_followed_have_to_come_from_the_score(folder):
    """The ledger agrees with the changed weights, the prices do not."""
    db = sqlite3.connect(folder / "inputs.sqlite")
    hour, body = db.execute(
        "select hour, body from base where hour < ? order by hour desc", (LAST - 1,)
    ).fetchone()
    db.close()
    changed = json.dumps([x + 0.01 for x in json.loads(body)])
    change(folder, "inputs", "update base set body = ? where hour = ?", changed, hour)
    c = case(folder)
    c.runner.advance("base")
    c.rows = c.read(c.runner.books["base"][0])
    c.runner.books["base"] = record.Book(":memory:", "base"), c.runner.books["base"][1]
    with pytest.raises(v.NotYet, match="D120 weights"):
        v.verdict(c)


def test_progress_while_the_record_runs(tmp_path, folder):
    recorded(tmp_path / "early", [FIRST])
    shown = v.progress(case(tmp_path / "early", FIRST))
    assert shown["problem"] is None and shown["hours"] == 0
    recorded(tmp_path / "running", [t.START + 60, t.START + 200])
    shown = v.progress(case(tmp_path / "running", t.START + 200))
    assert (shown["hours"], shown["of"], shown["problem"]) == (199, 336, None)
    assert shown["held weeks"] == {"R": 2, "D": 2}
    assert feeds.stamp(t.START + 199) in shown["recomputed"]
    assert not any("equity" in k or "return" in k or "fall" in k for k in shown)
    # the recorder was switched off
    late = v.progress(case(tmp_path / "running", t.START + 230))
    assert "no bar" in late["problem"]


def test_an_undecided_week_is_named_as_the_problem(tmp_path):
    def hole(market):
        market.missing = {("C08USDT", t.START + 163)}

    recorded(tmp_path, [t.START + 60, t.START + 180], hole)
    shown = v.progress(case(tmp_path, t.START + 180))
    assert "undecided" in shown["problem"] and shown["recomputed"].startswith("equal")
    with pytest.raises(v.NotYet):
        v.verdict(case(tmp_path, t.START + 180))
    recorded(tmp_path / "first", [t.START + 5], lambda m: m.missing.add(("C08USDT", t.START - 9)))
    shown = v.progress(case(tmp_path / "first", t.START + 5))
    assert "undecided" in shown["problem"] and shown["recomputed"].startswith("equal")


# --- files ----------------------------------------------------------------------------------


def hashes(folder):
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in folder.iterdir()}


def test_the_record_is_only_read(folder, monkeypatch):
    real, opened = sqlite3.connect, []

    def connect(path, **options):
        opened.append(str(path))
        return real(path, **options)

    monkeypatch.setattr(sqlite3, "connect", connect)
    v.snapshot(folder)
    files = [x for x in opened if x != ":memory:"]
    # the ledger first, so that the inputs copied later cover it
    assert [x.split("/")[-1] for x in files] == ["base.sqlite?mode=ro", "inputs.sqlite?mode=ro"]
    before = hashes(folder)
    v.verdict(case(folder))
    v.progress(case(folder))
    assert hashes(folder) == before


def test_other_records_are_refused(folder, tmp_path):
    recorded(tmp_path / "trial", [t.START - 5], mode="trial")
    with pytest.raises(SystemExit, match="trial"):
        v.snapshot(tmp_path / "trial")
    with pytest.raises(SystemExit, match="does not exist"):
        v.snapshot(tmp_path)
    assert not (tmp_path / "base.sqlite").exists()
    change(folder, "base", "update identity set key = 'two'")
    with pytest.raises(SystemExit, match="one record"):
        v.snapshot(folder)


def test_the_verdict_is_written_once(tmp_path):
    path = tmp_path / "verdict.json"
    assert v.keep(path, {"verdict": "FAIL", "x": 0.1}, {"at": "now"})
    body = path.read_bytes()
    assert not v.keep(path, {"verdict": "FAIL", "x": 0.1}, {"at": "later"})
    with pytest.raises(SystemExit, match="another result"):
        v.keep(path, {"verdict": "PASS", "x": 0.1}, {"at": "later"})
    assert path.read_bytes() == body and list(tmp_path.iterdir()) == [path]


def test_only_the_merged_tool_may_judge(monkeypatch):
    answers = {"merged": [], "diff": ""}
    monkeypatch.setattr(record, "merged", lambda *words: answers["merged"])
    monkeypatch.setattr(record, "git", lambda *words: answers["diff"])
    with pytest.raises(SystemExit):
        v.reviewed()
    answers["merged"] = ["abc"]
    assert v.reviewed() == "abc"
    answers["diff"] = v.TOOL
    with pytest.raises(SystemExit):
        v.reviewed()


def test_the_command_judges_only_when_asked(folder, monkeypatch, capsys):
    at = feeds.ORIGIN + (LAST + 3) * feeds.HOUR_MS
    command(monkeypatch, folder, at)
    shown = capsys.readouterr().out
    assert "recomputed: equal" in shown and "PASS" not in shown and "FAIL" not in shown
    assert not (folder / "verdict.json").exists()
    command(monkeypatch, folder, at, "--judge")
    kept = json.loads((folder / "verdict.json").read_text("utf-8"))
    assert kept["result"]["verdict"] in ("PASS", "FAIL")
    assert (kept["about"]["tool"], kept["about"]["versions"]) == ("tool", ["abc"])
    checked = []
    real = v.verdict
    monkeypatch.setattr(v, "verdict", lambda c: checked.append(c) or real(c))
    command(monkeypatch, folder, at, "--judge")
    assert "the same as the verdict already written" in capsys.readouterr().out and checked


def test_the_code_has_to_be_the_registered_one(folder, monkeypatch):
    change(folder, "inputs", "insert into campaign values(0, 'old', 0, 0)")
    change(folder, "inputs", "insert into campaign values(1, 'new', 0, 0)")
    asked = []

    def differs(commit):
        asked.append(commit)
        raise SystemExit("not the registered version")

    monkeypatch.setattr(record, "check_code", differs)
    monkeypatch.setattr(sys, "argv", ["d121_verdict", "--folder", str(folder)])
    with pytest.raises(SystemExit, match="not the registered"):
        v.main()
    assert asked == ["new"]
