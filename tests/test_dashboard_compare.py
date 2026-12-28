"""The comparison page on written-out files. No worker, database or network."""

import copy
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from test_dashboard_paper import payload

from richletsgo_dashboard import compare, research
from richletsgo_dashboard.app import create_app
from richletsgo_dashboard.control import Disconnected
from richletsgo_dashboard.security import Auth
from richletsgo_dashboard.source import FakeSource

START = datetime(2027, 1, 4, tzinfo=UTC)
FIRST = START + timedelta(hours=1)
HOUR = timedelta(hours=1)


def text(at):
    return at.strftime("%Y-%m-%dT%H:%MZ")


def state(equity, scale=1):
    part = {"equity": equity / 2, "fees": 0.001, "funding": -0.0002, "traded": 1.0}
    quantity = {"BTCUSDT": 0.001 * scale}
    return {
        "equity": equity,
        "drawdown": 0.031,
        "ledgers": {"R": part | {"quantity": quantity}, "D": part | {"quantity": {}}},
    }


def ledger(settled, capital, weekly, equity):
    return {
        "status": "running",
        "problem": None,
        "reason": None,
        "settled": text(settled),
        "behind": 0,
        "capital": capital,
        "confirmed": state(equity),
        "weekly": [[text(FIRST + timedelta(weeks=i)), x] for i, x in enumerate(weekly)],
        "open": state(equity) | {"worth": equity * 1.001},
    }


def running(settled):
    """Ten days in: base +2%, small +1%."""
    skipped = [
        {"strategy": "R", "symbol": "ETHUSDT", "kind": "enter", "reason": "notional", "amount": 4.2}
    ]
    small = ledger(settled, 250.0, [250.0, 251.0], 252.5)
    small["open"] |= {"exposure": 0.4, "skipped": skipped}
    return {
        "at": (settled + timedelta(minutes=2)).isoformat(),
        "mode": "registered",
        "campaign": "abc",
        "start": text(START),
        "verdict": "2027-07-05T01:00Z",
        "hour": text(settled),
        "week": {
            "hour": 45528,
            "factor": 1.25,
            "btc": {"volatility": 0.45, "close": 50000.0, "average": 48000.0},
            "top": [f"C{i}USDT" for i in range(10)],
            "turnover": [1e7] * 10,
            "weights": {"C3USDT": 0.2},
            "excluded": {"OLDUSDT": "ended 2026-12-01T09:00Z"},
        },
        "score": None,
        "collecting": None,
        "planning": None,
        "limits": None,
        "base": ledger(settled, 1.0, [1.0, 1.01], 1.02),
        "small": small,
    }


def waiting(at):
    empty = {"status": "waiting", "problem": None}
    return running(FIRST) | {
        "at": at.isoformat(),
        "hour": text(at.replace(minute=0)),
        "week": None,
        "base": empty,
        "small": empty,
    }


def curve(hours, step=0.0001):
    """A steady rise with one deep hour just before the first fill of D121 and one after it."""
    equity = [round(1 + step * i, 10) for i in range(hours + 1)]
    low = [x - 0.00001 for x in equity[:-1]]
    since = (FIRST - research.START) // HOUR
    low[since - 1] = 0.5
    if hours > since + 5:
        low[since + 5] = 0.9
    return {"start": research.START.isoformat(), "equity": equity, "low": low}


SETTLED = FIRST + timedelta(days=10)
NOW = SETTLED + timedelta(minutes=3)
SPAN = (SETTLED - research.START) // HOUR


@pytest.fixture
def folder(tmp_path, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr("richletsgo_dashboard.app.datetime", Clock)
    return tmp_path


def put(folder, d121=None, line=None, d120=None):
    for name, value in (("d121-paper", d121), ("d120-curve", line), ("d120-paper", d120)):
        if value is not None:
            (folder / f"{name}.json").write_text(json.dumps(value), encoding="utf-8")


def d120(at):
    hour = at.replace(minute=0)
    decision = hour.replace(hour=hour.hour // 4 * 4)
    return payload() | {
        "at": at.isoformat(),
        "hour": hour.isoformat(),
        "decision": decision.isoformat(),
    }


def client(folder):
    app = create_app(
        FakeSource(),
        Auth(code=lambda: None, clock=lambda: 0),
        Disconnected(),
        port=8767,
        paper_dir=folder,
        d121_dir=folder,
    )
    return TestClient(app, base_url="http://127.0.0.1:8767")


def test_the_same_period_is_compared_and_totals_stay_apart(folder):
    put(folder, running(SETTLED), curve(SPAN), d120(NOW))
    found = compare.Comparison(folder, folder).read(NOW)
    assert not any(found["late"].values())
    base, small = found["pairs"]["base"], found["pairs"]["small"]
    assert (base.since, base.until) == (FIRST, SETTLED) == (small.since, small.until)
    begin = Decimal(1) + Decimal("0.0001") * ((FIRST - research.START) // HOUR)
    assert base.d120 == (1 + Decimal("0.0001") * SPAN) / begin - 1
    assert base.ledger == Decimal("0.02") and small.ledger == Decimal("0.01")
    # the deep hour before the first fill is outside, the later one inside
    peak = begin + 5 * Decimal("0.0001")  # it had risen for five hours by then
    assert base.d120_fall == 1 - Decimal("0.9") / peak
    assert base.ledger_fall == Decimal("0.031")
    week = found["weeks"]
    assert len(week) == 1 and week[0].since == FIRST
    assert week[0].base == Decimal("0.01") and week[0].small == Decimal("0.004")
    page = client(folder).get("/compare").text
    for shown in ("+2.00%", "+1.00%", "01.04 10:00<br>~ 01.14 10:00", "252.50 USDT", "1.25배"):
        assert shown in page
    assert "최소 금액 미달" in page and "20.00%" in page and "<form" not in page
    assert "진행 중" in page and "기록 멈춤" not in page


def test_before_the_start_nothing_is_compared(folder):
    put(folder, waiting(NOW), curve(SPAN), d120(NOW))
    page = client(folder).get("/compare").text
    assert page.count("시작 대기") == 2 and "첫 판단 2027.01.04 09:00" in page
    assert "첫 체결 한 시간 뒤부터" in page and "%p" not in page
    assert "1.00 USDT" not in page  # the file does not name the capital yet
    data = running(FIRST) | {"base": ledger(FIRST, 1.0, [1.0], 1.0)}
    data["small"] = ledger(FIRST, 250.0, [250.0], 250.0)
    put(folder, data)
    assert compare.Comparison(folder, folder).read(NOW)["pairs"] == {}  # no hour has passed


def test_missing_files_are_said_and_do_not_stop_the_other_side(folder):
    page = client(folder).get("/compare")
    assert page.status_code == 200 and page.text.count("자료 없음") == 3
    put(folder, d120=d120(NOW))
    page = client(folder).get("/compare").text
    assert page.count("자료 없음") == 2 and "-0.01%" in page
    put(folder, running(SETTLED))
    page = client(folder).get("/compare").text  # no curve yet: totals only
    assert "+2.00%" in page and "함께 확정한 구간이 아직 없습니다" in page


def test_one_side_behind_keeps_the_last_common_hour(folder):
    view = compare.Comparison(folder, folder)
    put(folder, running(SETTLED - HOUR), curve(SPAN - 1), d120(NOW))
    assert view.read(NOW)["pairs"]["base"].until == SETTLED - HOUR
    put(folder, running(SETTLED))  # D120 has not closed this hour yet
    assert view.read(NOW)["pairs"]["base"].until == SETTLED - HOUR
    # a dashboard that has just been started knows only the last common Monday
    fresh = compare.Comparison(folder, folder).read(NOW)["pairs"]["base"]
    assert fresh.until == FIRST + timedelta(weeks=1) and fresh.ledger == Decimal("0.01")
    assert fresh.ledger_fall is None
    small = compare.Comparison(folder, folder).read(NOW)["pairs"]["small"]
    assert small.ledger == Decimal("0.004")
    put(folder, line=curve(SPAN))
    assert view.read(NOW)["pairs"]["base"].until == SETTLED


def swapped(kind, **change):
    """Another record with the same start, in the same folder."""
    return (waiting(NOW) if kind == "waiting" else running(kind)) | change


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ({"mode": "trial", "campaign": ""}, swapped("waiting", campaign="other")),
        ({}, swapped("waiting", campaign="other")),
        ({}, swapped("waiting")),
        ({"mode": "trial", "campaign": ""}, swapped("waiting", mode="trial", campaign="")),
        ({}, swapped(FIRST + 5 * HOUR, campaign="other")),
        ({}, swapped(SETTLED, campaign="other")),
        ({}, swapped(FIRST + 5 * HOUR)),
    ],
)
def test_values_of_another_record_are_not_kept(folder, before, after):
    view = compare.Comparison(folder, folder)
    put(folder, running(SETTLED) | before, curve(SPAN), d120(NOW))
    first = view.read(NOW)
    assert first["pairs"]["base"].ledger == Decimal("0.02")
    after = copy.deepcopy(after)
    for name in ("base", "small"):
        if after[name].get("settled") == text(FIRST + 5 * HOUR):  # its first week
            after[name]["weekly"] = after[name]["weekly"][:1]
    put(folder, after)
    (folder / "d120-curve.json").unlink()
    found = view.read(NOW)
    assert found["record"] and found["pairs"] == {} and found["mark"] != first["mark"]
    put(folder, running(SETTLED) | before)  # and they do not come back either
    assert view.read(NOW)["pairs"] == {}


def test_each_trial_file_stands_alone(folder):
    view = compare.Comparison(folder, folder)
    trial = {"mode": "trial", "campaign": ""}
    put(folder, running(SETTLED - HOUR) | trial, curve(SPAN - 1), d120(NOW))
    assert view.read(NOW)["pairs"]["base"].until == SETTLED - HOUR
    put(folder, running(SETTLED) | trial)  # may be a different trial: only what it names itself
    assert view.read(NOW)["pairs"]["base"].until == FIRST + timedelta(weeks=1)


def test_one_ledger_without_a_boundary_loses_only_its_own_values(folder):
    view = compare.Comparison(folder, folder)
    put(folder, running(SETTLED), curve(SPAN), d120(NOW))
    assert set(view.read(NOW)["pairs"]) == {"base", "small"}
    put(folder, running(SETTLED) | {"small": waiting(NOW)["small"]})
    (folder / "d120-curve.json").unlink()
    assert set(view.read(NOW)["pairs"]) == {"base"}


def test_the_campaign_alone_loads_the_page_again(folder):
    view = compare.Comparison(folder, folder)
    marks = set()
    for campaign in ("one", "two"):
        put(folder, waiting(NOW) | {"campaign": campaign})
        marks.add(view.read(NOW)["mark"])
    assert len(marks) == 2


def test_a_held_small_ledger_does_not_hold_the_base(folder):
    data = running(SETTLED)
    stuck = ledger(SETTLED - 30 * HOUR, 250.0, [250.0, 251.0], 251.5)
    problem = {"reason": "C3USDT has no contract limits", "since": None, "late": False}
    data["small"] = stuck | {"status": "held", "behind": 30, "problem": problem, "open": None}
    put(folder, data, curve(SPAN), d120(NOW))
    found = compare.Comparison(folder, folder).read(NOW)
    assert found["pairs"]["base"].until == SETTLED
    assert found["pairs"]["small"].until == SETTLED - 30 * HOUR
    page = client(folder).get("/compare").text
    assert "보류: C3USDT has no contract limits" in page and "30시간 분이" in page


def test_an_ended_record_says_why(folder):
    data = running(SETTLED)
    for name in ("base", "small"):
        data[name] |= {"status": "ended", "reason": "only 8 contracts are eligible", "open": None}
    data["week"] = {"hour": 45528, "shortage": "only 8 contracts are eligible"}
    put(folder, data, curve(SPAN), d120(NOW))
    page = client(folder).get("/compare").text
    assert page.count("종료 · 미판정") == 2 and "적격 종목 부족: only 8" in page


def test_old_files_keep_their_values_and_are_called_stopped(folder):
    then = SETTLED - 5 * HOUR
    put(folder, running(then), curve(SPAN - 5), d120(then + timedelta(minutes=2)))
    page = client(folder).get("/compare").text
    assert page.count("기록 멈춤") == 3 and "+2.00%" in page
    status = client(folder).get("/api/compare").json()
    assert status["delayed"] and status["fields"]["base-open"] == "+2.10%"


def broken():
    good = running(SETTLED)

    def change(*path, value):
        data = copy.deepcopy(good)
        spot = data
        for key in path[:-1]:
            spot = spot[key]
        spot[path[-1]] = value
        return data

    return [
        change("mode", value="other"),
        change("campaign", value=""),
        change("campaign", value=None),
        change("week", value={}),
        change("week", value={"hour": 45528}),
        change("week", value={"hour": 45528, "shortage": ""}),
        change("week", "factor", value=None),
        change("week", "btc", value=None),
        change("week", value=good["week"] | {"top": [], "weights": {}}),
        change("week", "top", value=["C1USDT"] * 10),
        change("week", "weights", value={"OTHERUSDT": 0.2}),
        change("at", value=(NOW + timedelta(minutes=1)).isoformat()),
        change("start", value="2027-01-05T00:00Z"),
        change("verdict", value="2027-08-05T01:00Z"),
        change("hour", value=text(SETTLED + 3 * HOUR)),
        change("base", "settled", value=text(SETTLED + HOUR)),
        change("base", "behind", value=2),
        change("base", "status", value="waiting"),
        change("base", "weekly", value=[[text(FIRST), 1.0]]),
        change("base", "weekly", value=[]),
        change("base", "confirmed", "equity", value=-1),
        change("base", "confirmed", value=None),
        change("small", "confirmed", "drawdown", value=1.5),
    ]


@pytest.mark.parametrize("data", broken())
def test_a_file_that_contradicts_itself_is_not_shown(folder, data):
    put(folder, data, curve(SPAN), d120(NOW))
    assert compare.Comparison(folder, folder).read(NOW)["record"] is None
    c = client(folder)
    page, status = c.get("/compare"), c.get("/api/compare")
    assert page.status_code == status.status_code == 200
    assert page.text.count("자료 없음") == 2 and "-0.01%" in page.text  # D120 stays
    assert status.json()["fields"]["d120-total"] == "-0.01%"


def spots(data, path=()):
    """Every place in the file, however deep."""
    for key in data if isinstance(data, dict) else range(len(data)):
        yield (*path, key)
        if isinstance(data[key], dict | list):
            yield from spots(data[key], (*path, key))


def test_no_damaged_file_takes_the_page_down(folder):
    """One place at a time is removed or replaced. D120 is shown whatever becomes of D121."""
    good = running(SETTLED)
    put(folder, line=curve(SPAN), d120=d120(NOW))
    c, tried = client(folder), 0
    for path in spots(good):
        for value in ("gone", None, {}, [], "", -1, 1e300, "9999-12-31T23:00Z"):
            data = copy.deepcopy(good)
            spot = data
            for key in path[:-1]:
                spot = spot[key]
            if value == "gone":
                del spot[path[-1]]
            else:
                spot[path[-1]] = value
            put(folder, data)
            page, status = c.get("/compare"), c.get("/api/compare")
            assert page.status_code == status.status_code == 200, (path, value)
            assert "-0.01%" in page.text, (path, value)
            tried += 1
    assert tried > 800


@pytest.mark.parametrize(
    "change",
    [{"start": "2026-12-25T00:00:00Z"}, {"equity": [2.0]}, {"low": []}, {"equity": []}],
)
def test_a_wrong_curve_is_not_used(folder, change):
    put(folder, running(SETTLED), curve(SPAN) | change)
    assert compare.Comparison(folder, folder).read(NOW)["pairs"] == {}


def test_a_trial_is_labelled_and_the_page_stays_read_only(folder):
    put(folder, running(SETTLED) | {"mode": "trial"}, curve(SPAN), d120(NOW))
    c = client(folder)
    assert "정식 기록이 아닙니다" in c.get("/compare").text
    assert c.post("/compare").status_code == 403
    assert c.post("/api/compare", headers={"origin": "http://127.0.0.1:8767"}).status_code == 405
    assert c.get("/api/compare", headers={"host": "outside.test"}).status_code == 400


def test_the_page_reloads_only_for_confirmed_changes(folder):
    c = client(folder)
    data = running(SETTLED)
    put(folder, data, curve(SPAN), d120(NOW))
    first = c.get("/api/compare").json()
    data["base"]["open"]["worth"] = 1.05
    put(folder, data)
    second = c.get("/api/compare").json()
    assert first["hour"] == second["hour"] and second["fields"]["base-open"] == "+5.00%"
    data["base"]["status"] = "late"
    put(folder, data)
    assert c.get("/api/compare").json()["hour"] != second["hour"]


def test_the_page_reloads_when_a_wait_becomes_a_hold_or_grows(folder):
    c, data = client(folder), running(SETTLED)

    def changed():
        put(folder, data)
        before, seen[0] = seen[0], c.get("/api/compare").json()["hour"]
        return before != seen[0]

    seen = [None]
    assert changed() and not changed()
    for place in ("collecting", "planning", "limits"):
        for late in (True, False):  # the same reason: first a wait, then a hold
            data[place] = {"reason": "no answer", "since": None, "late": late}
            assert changed(), (place, late)
    for late in (True, False):
        data["small"] |= {"problem": {"reason": "no answer", "since": None, "late": late}}
        assert changed(), late
    for hours in (1, 2):  # the clock moves on while the ledger stands still
        data["hour"] = text(SETTLED + hours * HOUR)
        data["at"] = (SETTLED + hours * HOUR).isoformat()
        for name in ("base", "small"):
            data[name]["behind"] = hours
        put(folder, data)
        found = compare.Comparison(folder, folder).read(SETTLED + 3 * HOUR)
        assert found["record"].base.behind == hours
        assert found["mark"] != seen[0]
        seen[0] = found["mark"]
