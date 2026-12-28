"""Order-free tests on generated inputs only."""

import json
import os
import subprocess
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


def test_curve_moves_to_the_next_open_like_the_official_measure():
    """The price jumps between two flat candles: the jump belongs to the hour before it."""
    bars = np.array([100.0, 101.0])[:, None].repeat(4, 1)
    m = {k: bars for k in "ohlc"} | {"f": np.zeros((2, 4))}
    w = np.zeros((3, 4))
    w[:, 0] = 1
    drawn = paper.curve({"begin": paper.BEGIN, "closed": m, "weights": {"main": w}})
    expected = paper.rec.measure(m, w[:-1], 0, 2)
    assert drawn["equity"] == pytest.approx([1, 1.01 - paper.rec.COST, 1.01 - paper.rec.COST])
    assert round((drawn["equity"][-1] - 1) * 100, 2) == expected["total_pct"] > 0.9


@pytest.mark.parametrize("gap", [0, 0.004])
@pytest.mark.parametrize("size", [0.6, 60])
def test_curve_agrees_with_the_official_measure(size, gap):
    """At any window: the return exactly, and the fall as M2-21 measures it."""
    rng = np.random.default_rng(3)
    n = 300
    c = 100 * np.exp(rng.normal(0, 0.006, (n, 4)).cumsum(0))
    o = np.vstack((np.full(4, 100.0), c[:-1])) * (1 + rng.normal(0, 1, (n, 4)) * gap)
    m = {"o": o, "h": np.maximum(o, c) * 1.003, "l": np.minimum(o, c) * 0.997, "c": c}
    m["f"] = np.where(np.arange(n)[:, None] % 8 == 7, 0.0003, 0.0)
    w = np.repeat(rng.choice([0, 0, 0.18, -0.18], (n // 10 + 1, 4)), 10, axis=0)[: n + 1] * size
    drawn = paper.curve({"begin": paper.BEGIN, "closed": m, "weights": {"main": w}})
    equity, low = np.array(drawn["equity"]), np.array(drawn["low"])
    assert len(equity) == n + 1 and len(low) == n and drawn["start"] == paper.stamp(paper.BEGIN)
    if size == 60:  # wiped out: nothing comes back
        assert paper.rec.measure(m, w[:-1], 0, n)["liquidated"] and equity[-1] == 0
        return
    for a, b in ((0, n), (0, 1), (37, 201), (120, n)):
        expected = paper.rec.measure(m, w[:-1], a, b)
        peak = np.maximum.accumulate(equity[a:b])
        fall = max((1 - low[a:b] / peak).max(), (1 - equity[a + 1 : b + 1] / peak).max(), 0)
        assert round((equity[b] / equity[a] - 1) * 100, 2) == expected["total_pct"]
        assert round(fall * 100, 2) == expected["mdd_pct"]


def test_current_bar_must_match(monkeypatch):
    monkeypatch.setattr(paper.rec, "bybit", lambda _: [["0", "100", "105", "95", "101"]])
    with pytest.raises(ValueError):
        paper.live_bar(paper.BEGIN)


def test_unfinished_last_candle_is_refused():
    frame = {"closed": {"c": np.full((3, 4), 100.0)}}
    paper.check_joined(frame, {"o": np.full(4, 100.0)})
    paper.check_joined({"closed": {"c": np.empty((0, 4))}}, {"o": np.full(4, 100.0)})
    with pytest.raises(ValueError, match="not final"):
        paper.check_joined(frame, {"o": np.array([100.0, 100.0, 100.1, 100.0])})


def test_worker_reloads_after_refusal_and_reports_the_reason(tmp_path, monkeypatch, capsys):
    loads, naps = [], []

    def load(path, hour):
        loads.append(hour)
        return {"end": hour, "closed": {"c": np.full((1, 4), 99.0 + len(loads))}}

    def nap(seconds):
        naps.append(seconds)
        if len(naps) == 3:
            raise KeyboardInterrupt

    monkeypatch.setattr(paper, "load", load)
    monkeypatch.setattr(paper, "current_hour", lambda: paper.BEGIN)
    monkeypatch.setattr(paper, "live_bar", lambda _: {"o": np.full(4, 101.0)})
    monkeypatch.setattr(paper, "snapshot", lambda frame, bar: {"decision": "now"})
    monkeypatch.setattr(paper, "curve", lambda frame: {"curve": frame["end"]})
    monkeypatch.setattr(paper.time, "sleep", nap)
    monkeypatch.setattr(
        sys, "argv", ["d120_paper", "--data", str(tmp_path), "--out", str(tmp_path), "--watch"]
    )
    with pytest.raises(KeyboardInterrupt):
        paper.main()
    # refused once, fetched again, then kept for the rest of the hour
    assert len(loads) == 2
    streams = capsys.readouterr()
    assert "Last closed candle was not final" in streams.err
    assert streams.out.count("updated") == 2


def test_replace_waits_for_a_reader(tmp_path, monkeypatch):
    real, calls = Path.replace, []

    def busy(self, target):
        calls.append(target)
        if len(calls) < 3:
            raise PermissionError
        return real(self, target)

    monkeypatch.setattr(paper.time, "sleep", lambda _: None)
    monkeypatch.setattr(Path, "replace", busy)
    paper.write(tmp_path, {"a": 1})
    assert json.loads((tmp_path / "d120-paper.json").read_bytes()) == {"a": 1}
    monkeypatch.setattr(Path, "replace", lambda *_: (_ for _ in ()).throw(PermissionError()))
    with pytest.raises(PermissionError):
        paper.write(tmp_path, {"a": 2})


def test_worker_limits_blas_threads():
    tools = Path(paper.__file__).parent
    env = {k: v for k, v in os.environ.items() if k != "OPENBLAS_NUM_THREADS"}
    code = "import os, sys; import d120_paper; print(os.environ['OPENBLAS_NUM_THREADS'])"
    done = subprocess.run(
        [sys.executable, "-c", code], cwd=tools, env=env, capture_output=True, text=True, check=True
    )
    assert done.stdout.strip() == "1"
