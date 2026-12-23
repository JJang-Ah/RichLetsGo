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


def test_refits_follow_calendar_quarters() -> None:
    end = rec.hours_since_origin("2027-04-02")
    days = [(q + 1) // 24 for q in rec.quarters("2026-12-24", end)]
    assert [str(rec.ORIGIN + np.timedelta64(d, "D")) for d in days] == [
        "2026-10-01",
        "2027-01-01",
        "2027-04-01",
    ]
