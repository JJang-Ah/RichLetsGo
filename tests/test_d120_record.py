"""D120 forward record: no look-ahead, sizing caps, costs and liquidation."""

import importlib.util
from pathlib import Path
from typing import Any

import pytest

np = pytest.importorskip("numpy")
SPEC = importlib.util.spec_from_file_location(
    "d120_record", Path(__file__).resolve().parents[1] / "tools" / "d120_record.py"
)
assert SPEC and SPEC.loader
rec = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(rec)


def market(days: int) -> dict[str, Any]:
    rng = np.random.default_rng(7)
    c = 100 * np.exp(np.cumsum(rng.normal(0, 0.006, (days * 24, 4)), 0))
    o = np.r_[np.full((1, 4), 100.0), c[:-1]]
    return {
        "o": o,
        "h": np.maximum(o, c) * 1.001,
        "l": np.minimum(o, c) * 0.999,
        "c": c,
        "f": np.zeros_like(c),
        "live": np.zeros(4, int),
    }


def test_later_prices_never_change_earlier_scores() -> None:
    a = market(200)
    cut, refits = 180 * 24, [120 * 24 - 1, 160 * 24 - 1]
    b = {k: v.copy() for k, v in a.items()}
    for k in "ohlc":
        b[k][cut:] *= 1.7
    b["f"][cut:] = 0.01
    _, p1, d1 = rec.score(a, refits)
    _, p2, d2 = rec.score(b, refits)
    assert (p1[:cut] == p2[:cut]).all() and (d1[:cut] == d2[:cut]).all()
    assert (p1[cut:] != p2[cut:]).any()


def test_a_later_price_level_never_changes_a_signal_in_a_flat_market() -> None:
    a = np.full(4800, 100.0)
    a[3123] = 100.00001
    b = a.copy()
    b[3360:] = 120
    before, after = rec.signals(a, a, a), rec.signals(b, b, b)
    assert (before[:3360] == after[:3360]).all()
    flat = np.full(800, 100.1)
    assert not rec.signals(flat, flat, flat)[:, 12:18].any()


def test_positions_from_before_the_start_are_not_recorded() -> None:
    hours, direction = np.arange(3, 96, 4), np.ones((96, 4))
    points, plan = np.zeros((96, 4)), (0.0, 0.0, 0.72)
    m = {k: np.full((96, 4), 100.0) for k in "ohlc"} | {"f": np.zeros((96, 4))}
    points[19, 0] = 99
    w = rec.exposures(rec.recorded(hours, 24), points, direction, plan)
    result = rec.measure(m, w, 24, 96)
    assert not w.any() and result["chances"] == 0 and result["total_pct"] == 0
    points[23, 0] = 99  # decided at the close that is also the start
    w = rec.exposures(rec.recorded(hours, 24), points, direction, plan)
    assert w[23, 0] == 0 and w[24, 0] == pytest.approx(0.12)
    result = rec.measure(m, w, 24, 96)
    assert result["chances"] == 1
    assert result["total_pct"] == pytest.approx(-2 * 0.12 * rec.COST * 100, abs=0.005)


def test_position_starts_at_the_next_open_and_total_is_capped() -> None:
    hours = np.arange(3, 99, 4)
    points, direction = np.zeros((100, 4)), np.ones((100, 4))
    points[3] = [99, 0, 0, 0]
    w = rec.exposures(hours, points, direction, (1.0, 2.0, 3.0))
    assert w[3].sum() == 0 and w[4, 0] == pytest.approx(3 / 6)
    assert w[27, 0] == pytest.approx(3 / 6) and w[28, 0] == 0
    points[:] = 99
    w = rec.exposures(hours, points, direction, (0.0, 0.0, 3.0))
    assert np.abs(w).sum(1).max() == pytest.approx(3)


def test_coin_limit_binds_only_on_a_concentrated_position() -> None:
    hours = np.arange(3, 99, 4)
    points, direction = np.zeros((100, 4)), -np.ones((100, 4))
    points[:, 0] = 99
    w = rec.exposures(hours, points, direction, (0.0, 0.0, 0.72), 0.36)
    assert w.min() == pytest.approx(-0.36) and not w[:, 1:].any()
    points[:] = 99
    w = rec.exposures(hours, points, direction, (0.0, 0.0, 0.72), 0.36)
    assert w.min() == pytest.approx(-0.18)


def test_costs_funding_and_liquidation() -> None:
    m = {k: np.full((48, 4), 100.0) for k in "ohlc"} | {"f": np.zeros((48, 4))}
    w = np.zeros((48, 4))
    w[2:10, 0] = 3
    flat = rec.measure(m, w, 0, 48)
    assert flat["total_pct"] == pytest.approx(((1 - 3 * rec.COST) ** 2 - 1) * 100, abs=0.01)
    m["f"][5, 0] = 0.001
    assert rec.measure(m, w, 0, 48)["total_pct"] < flat["total_pct"] - 0.25
    m["l"][6, 0] = 66.0
    assert rec.measure(m, w, 0, 48)["liquidated"]
    assert rec.measure(m, w, 0, 48)["total_pct"] == -100


def test_entry_cost_counts_toward_liquidation_and_nothing_counts_after_it() -> None:
    m = {k: np.full((96, 4), 100.0) for k in "ohlc"} | {"f": np.zeros((96, 4))}
    w = np.zeros((96, 4))
    w[1, 0] = w[50, 0] = 3
    m["l"][1, 0] = 68.7  # 0.061 of equity left before the entry cost, 0.05875 after; limit 0.06
    result = rec.measure(m, w, 0, 96)
    assert result["liquidated"] and result["chances"] == 1 and result["total_pct"] == -100
    m["l"][1, 0] = 69.0
    result = rec.measure(m, w, 0, 96)
    assert not result["liquidated"] and result["chances"] == 2
    assert result["mdd_pct"] == pytest.approx((3 * 0.31 + 3 * rec.COST) * 100, abs=0.01)


EIGHT = list(range(8, 97, 8))
HOURLY = list(range(1, 97))


def without(hours: list[int], *missing: int) -> list[int]:
    assert set(missing) <= set(hours)
    return [t for t in hours if t not in missing]


@pytest.mark.parametrize(
    "hours",
    [
        EIGHT,
        HOURLY,
        [8, *range(9, 97)],  # 8 -> 1 hour, eight hours after the start
        [*range(8, 41, 8), *range(41, 57), *range(64, 97, 8)],  # 8 -> 1 -> 8
        [*range(8, 25, 8), *range(26, 57, 2), *range(64, 97, 8)],  # 8 -> 2 -> 8, as SOL in 2022
        [*range(4, 45, 4), *range(45, 97)],  # 4 -> 1 between two 8-hour marks
        [*range(1, 25), *range(26, 49, 2), *range(49, 97)],  # 1 -> 2 for a whole day -> 1
    ],
)
def test_complete_funding_is_accepted(hours: list[int]) -> None:
    rec.check_settlements("X", [t * rec.HOUR_MS for t in hours], 0, 96 * rec.HOUR_MS)


@pytest.mark.parametrize(
    ("hours", "problem"),
    [
        ([], "missing"),
        (EIGHT[:4] + EIGHT[5:], "missing"),
        (EIGHT[:-1], "missing"),
        (EIGHT + EIGHT[:1], "repeated"),
        ([*EIGHT, 9.5], "unexpected time"),
        ([*EIGHT, 97], "unexpected time"),
        (without(HOURLY, 10), "hole"),
        (without(HOURLY, 10, 12), "hole"),
        (without(HOURLY, 10, 12, 14), "hole"),
        (without(HOURLY, 10, 11, 13, 14), "hole"),
        (without(HOURLY, *range(9, 30, 2)), "hole"),  # every other one for 22 hours
        (without(HOURLY, 1), "hole"),
        (without(HOURLY, 95), "hole"),
        (without(HOURLY, 93, 95), "hole"),
        (without(list(range(2, 97, 2)), 10, 14), "hole"),
        ([*range(8, 41, 8), *range(42, 57), *range(64, 97, 8)], "hole"),  # first of a faster pace
        ([*range(1, 89), 96], "hole"),  # a slowdown not yet a day old
    ],
)
def test_doubtful_funding_stops_the_record(hours: list[float], problem: str) -> None:
    with pytest.raises(SystemExit, match=problem):
        rec.check_settlements("X", [int(t * rec.HOUR_MS) for t in hours], 0, 96 * rec.HOUR_MS)


def test_new_days_keep_each_rate_and_stop_on_an_empty_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, end = 10 * 24, 12 * 24
    origin = int(rec.ORIGIN.astype("datetime64[ms]").astype("int64"))
    old = {k: np.full((first, 4), 100.0) for k in "ohlc"} | {"f": np.zeros((first, 4))}
    old["live"] = np.zeros(4, int)
    times = [origin + h * rec.HOUR_MS for h in range(first, end + 1)]
    funding = [
        {"fundingRateTimestamp": str(t), "fundingRate": "0.0001" if i else "0"}
        for i, t in enumerate(times[8::8])
    ]

    def reply(path: str) -> list[Any]:
        return funding if path.startswith("funding") else [[str(t), *"1111"] for t in times[:-1]]

    monkeypatch.setattr(rec, "bybit", reply)
    grown = rec.add_new_days(old, end)
    assert np.flatnonzero(grown["f"][:, 0]).tolist() == [first + h for h in (15, 23, 31, 39, 47)]
    funding.clear()
    with pytest.raises(SystemExit, match="missing"):
        rec.add_new_days(old, end)


def test_equal_holes_in_a_row_cannot_lower_the_funding_cost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, end = 10 * 24, 11 * 24
    start = int(rec.ORIGIN.astype("datetime64[ms]").astype("int64")) + first * rec.HOUR_MS
    old = {k: np.full((first, 4), 100.0) for k in "ohlc"} | {"f": np.zeros((first, 4))}
    old["live"] = np.zeros(4, int)
    settled = list(range(1, 25))

    def reply(path: str) -> list[Any]:
        if path.startswith("kline"):
            return [[str(start + h * rec.HOUR_MS), *["100"] * 4] for h in range(24)]
        return [
            {"fundingRateTimestamp": str(start + h * rec.HOUR_MS), "fundingRate": "0.0001"}
            for h in settled
        ]

    monkeypatch.setattr(rec, "bybit", reply)
    w = np.zeros((end, 4))
    w[first : end - 1, 0] = 0.72
    result = rec.measure(rec.add_new_days(old, end), w, first, end)
    assert result["total_pct"] == pytest.approx(-0.27, abs=0.005)
    settled.remove(10)
    settled.remove(12)
    with pytest.raises(SystemExit, match="hole"):
        rec.add_new_days(old, end)


def test_refits_follow_calendar_quarters() -> None:
    end = rec.hours_since_origin("2027-04-02")
    days = [(q + 1) // 24 for q in rec.quarters("2026-12-24", end)]
    assert [str(rec.ORIGIN + np.timedelta64(d, "D")) for d in days] == [
        "2026-10-01",
        "2027-01-01",
        "2027-04-01",
    ]
