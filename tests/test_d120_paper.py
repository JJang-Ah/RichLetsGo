"""Order-free tests on generated inputs only."""

import json
import sys
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
try:
    import d120_paper as paper
finally:
    sys.path.pop(0)


def test_partial_day_no_future_and_same_boundary():
    n = 180 * 24
    end = n - 11
    begin = 160 * 24
    refits = [120 * 24 - 1, 165 * 24 - 1]
    rng = np.random.default_rng(17)
    c = 100 * np.exp(rng.normal(0, 0.005, (n, 4)).cumsum(0))
    o = np.vstack((np.full(4, 100.0), c[:-1]))
    m = {"o": o, "h": np.maximum(o, c), "l": np.minimum(o, c), "c": c, "f": np.zeros_like(c)}
    live = np.zeros(4, int)
    frame = paper.prepare({k: v[:end] for k, v in m.items()} | {"live": live}, begin, refits)
    hours, p, d = paper.rec.score(m | {"live": live}, refits)
    last = hours[hours < end][-1]
    assert frame["decision"] == last + 1
    np.testing.assert_array_equal(frame["scores"], p[last])
    for name, (plan, cap) in paper.rec.PLANS.items():
        expected = paper.rec.exposures(paper.rec.recorded(hours, begin), p, d, plan, cap)
        np.testing.assert_allclose(frame["weights"][name], expected[begin : end + 1])
        result = paper.rec.measure(m, expected, begin, end)
        closed = paper.rec.measure(frame["closed"], frame["weights"][name][:-1], 0, end - begin)
        assert result == closed


def test_simulated_change_and_cost(tmp_path):
    m = {k: np.full((24, 4), 100.0) for k in "ohlc"} | {"f": np.zeros((24, 4))}
    bar = {k: v[-1] for k, v in m.items()}
    w = np.zeros((25, 4))
    w[:24, 0] = 0.12
    frame = dict(
        begin=paper.BEGIN,
        end=paper.BEGIN + 24,
        closed=m,
        decision=paper.BEGIN + 24,
        weights={"main": w},
        scores=np.zeros(4),
        sides=np.zeros(4),
    )
    result = paper.snapshot(frame, bar)
    assert result["plans"][0]["total_pct"] == -0.02
    assert [e["after"] for e in result["events"]] == [0, 0.12]
    paper.write(tmp_path, result)
    dest = tmp_path / "d120-paper.json"
    with pytest.raises(ValueError):
        paper.write(tmp_path, {"bad": float("nan")})
    assert json.loads(dest.read_bytes()) == result


def test_current_bar_must_match(monkeypatch):
    monkeypatch.setattr(paper.rec, "bybit", lambda _: [["0", "100", "105", "95", "101"]])
    with pytest.raises(ValueError):
        paper.live_bar(paper.BEGIN)
