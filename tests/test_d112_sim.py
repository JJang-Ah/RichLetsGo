"""D112 simulation on synthetic prices only."""

import math
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import d112_sim as sim

FIRST = date(2000, 1, 3)


def bars(closes, spread=1.0):
    out, last = [], closes[0]
    for i, c in enumerate(closes):
        day = (FIRST + timedelta(days=i)).isoformat()
        out.append(sim.Bar(day, last, max(last, c) + spread, min(last, c) - spread, c))
        last = c
    return out


def day(i):
    return (FIRST + timedelta(days=i)).isoformat()


def rising(n=260):
    return [100 + 0.1 * i for i in range(n)]


def test_size_fill_costs_and_funding_match_hand_calculation():
    data = {"A": bars(rising(202))}
    r = sim.simulate(data, 0.05, sim.JUDGE, day(200))
    atr = 2.1  # previous close is the open: range is spread*2 + 0.1
    q = math.floor(10_000 * 0.05 / (5 * atr) / 0.01 + 1e-9) * 0.01
    # Signal at close 199, buy at open 200, final sale at close 201 (no funding that day).
    buy, sell = data["A"][200].open * 1.001, data["A"][201].close * 0.999
    fees = q * (buy + sell) * 0.00055
    funding = q * data["A"][200].close * 0.0003
    assert r.entries == 1 and r.stops == r.trend_exits == r.resizes == 0
    assert r.equity[-1][1] == pytest.approx(10_000 + q * (sell - buy) - fees - funding)
    assert r.pnl["A"] == pytest.approx(r.equity[-1][1] - 10_000)
    assert r.costs["funding"] == pytest.approx(funding)


def test_future_prices_never_change_earlier_equity():
    closes = [100 + 0.1 * i + 4 * math.sin(i / 9) for i in range(400)]
    full = sim.simulate({"A": bars(closes)}, 0.1, sim.JUDGE, day(200)).equity
    changed = closes[:330] + [c * 0.5 for c in closes[330:]]
    other = sim.simulate({"A": bars(changed)}, 0.1, sim.JUDGE, day(200)).equity
    assert full[:130] == other[:130] and full[130:] != other[130:]


def test_gap_below_stop_fills_at_open_and_trend_exit_waits_for_next_open():
    b = bars(rising(205))
    crash = sim.Bar(b[202].day, 80, 81, 79, 80)
    after = [sim.Bar(x.day, 80, 81, 79, 80) for x in b[203:]]
    r = sim.simulate({"A": [*b[:202], crash, *after]}, 0.05, sim.FREE, day(200))
    q = math.floor(10_000 * 0.05 / (5 * 2.1) / 0.01 + 1e-9) * 0.01
    assert r.stops == 1 and r.entries == 1 and r.trend_exits == 0
    assert r.equity[-1][1] == pytest.approx(10_000 + q * (80 - b[200].open))

    # Falls below SMA200 (about 102) while staying above the stop (about 94).
    slow = [*(100 + 0.02 * i for i in range(202)), 101, 101, 101]
    assert slow[202] < sum(slow[3:203]) / 200
    r = sim.simulate({"A": bars(slow)}, 0.05, sim.FREE, day(200))
    assert (r.trend_exits, r.stops) == (1, 0)
    assert r.exposure[2] > 0 and r.exposure[3] == 0


def test_cap_shared_risk_and_warmup():
    calm = bars(rising(205), spread=0.01)
    r = sim.simulate({"A": calm, "B": calm}, 0.1, sim.FREE, day(200))
    assert max(r.exposure) == pytest.approx(3.0, abs=0.02)
    short = {"A": bars(rising(150))}
    assert sim.simulate(short, 0.1, sim.JUDGE, day(100)).entries == 0


def test_metrics_drawdown_periods_and_thresholds():
    r = sim.Result(
        equity=[("2000-01-31", 12_000.0), ("2000-02-29", 9_000.0), ("2009-12-31", 15_000.0)],
        exposure=[1, 0, 1],
        pnl={"A": 1.0},
    )
    m = sim.metrics(r)
    assert m["mdd"] == pytest.approx(0.25) and m["mdd_day"] == "2000-02-29"
    assert m["periods"] == {"2000-2008": -1000.0, "2009-2017": 6000.0}
    good = {"cagr": 0.15, "mdd": 0.2, "monthly_mean": 0.01, "t": 2.0, "periods": {"a": 1}}
    assert all(sim.judge({**good, "symbols": {"A": 1}}).values())
    assert not sim.judge({**good, "symbols": {"A": 0}})["symbols"]
    assert not sim.judge({**good, "symbols": {"A": 1}, "mdd": 0.2001})["mdd"]
