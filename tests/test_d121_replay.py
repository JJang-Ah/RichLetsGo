"""D121 rules and ledgers on generated inputs only. The research files are never opened here."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

np = pytest.importorskip("numpy")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
try:
    import d121_replay as study
    import d121_rules as rules
finally:
    sys.path.pop(0)

NAMES = [f"C{i:02d}USDT" for i in range(12)]


def closes(days: int, sigma: float, drift: float = 0.0) -> Any:
    """Daily closes whose returns alternate around `drift`, so the deviation is exactly sigma."""
    steps = np.where(np.arange(days - 1) % 2, sigma, -sigma) + drift
    return 100 * np.r_[1, np.cumprod(1 + steps)]


def window(volumes: Any) -> tuple[Any, Any]:
    turnover = np.zeros((rules.WINDOW, len(volumes)))
    turnover[400] = np.asarray(volumes, float) * 30  # one busy hour keeps the average exact
    return np.full_like(turnover, 10.0), turnover


# --- weekly factor --------------------------------------------------------------------------


def test_factor_above_and_below_the_average():
    rising = closes(90, 0.03, 0.004)
    assert rising[-1] > rising.mean()
    assert rules.weekly_factor(rising) == pytest.approx(1.5)
    falling = closes(90, 0.03, -0.004)
    assert falling[-1] < falling.mean()
    assert rules.weekly_factor(falling) == pytest.approx(0.75)


def test_factor_equal_to_the_average_counts_as_below():
    x = np.full(90, 100.0)
    x[60:89] = [105.0, 95.0] * 14 + [100.0]
    assert x[-1] == x.mean()
    size = 0.045 / rules.volatility(x)
    assert rules.weekly_factor(x) == pytest.approx(min(max(size / 2, 0.5), 2))


def test_factor_is_halved_before_it_is_limited():
    assert rules.weekly_factor(closes(90, 0.01, -0.001)) == 2.0  # 4.5, then 2.25, then 2
    assert rules.weekly_factor(closes(90, 0.01, 0.001)) == 2.0
    assert rules.weekly_factor(closes(90, 0.2, 0.03)) == 0.5


def test_factor_uses_the_population_deviation_of_28_returns():
    x = 100 + np.random.default_rng(1).normal(0, 3, 90)
    r = x[-28:] / x[-29:-1] - 1
    assert rules.volatility(x) == pytest.approx(((r - r.mean()) ** 2).mean() ** 0.5, rel=1e-12)
    y = x.copy()
    y[-30] *= 3  # outside the 29 closes
    assert rules.volatility(y) == rules.volatility(x)


@pytest.mark.parametrize("bad", [np.nan, 0.0, -1.0, np.inf])
def test_factor_stops_on_unusable_closes(bad):
    x = closes(90, 0.03)
    x[10] = bad
    with pytest.raises(rules.Hold):
        rules.weekly_factor(x)
    with pytest.raises(rules.Hold):
        rules.weekly_factor(closes(89, 0.03))
    with pytest.raises(rules.Hold):
        rules.weekly_factor(np.full(90, 5.0))


# --- ranking and picks ----------------------------------------------------------------------


def test_rank_orders_by_turnover_then_name_and_applies_the_floor():
    volumes = np.array([6, 9, 9, 7, 20, 5, 4.999, 8, 8.5, 30, 10, 11]) * 1e6
    close, turnover = window(volumes)
    assert rules.rank(NAMES, close, turnover) == [9, 4, 11, 10, 1, 2, 8, 7, 3, 0]
    volumes[[0, 1, 2]] = 1e6
    with pytest.raises(rules.Hold, match="8 contracts"):
        rules.rank(NAMES, *window(volumes))


GAPS = {"front": slice(0, 1), "end": slice(719, 720), "inside": slice(300, 301), "all": slice(720)}


@pytest.mark.parametrize("gap", GAPS.values(), ids=GAPS)
def test_rank_stops_on_any_gap_without_a_record(gap):
    close, turnover = window(np.arange(12, 0, -1) * 1e7)
    close[gap, 5] = np.nan
    with pytest.raises(rules.Hold, match=f"without a record: {NAMES[5]}"):
        rules.rank(NAMES, close, turnover)
    out = np.arange(12) == 5  # a dated listing or end inside the window
    assert rules.rank(NAMES, close, turnover, out) == [0, 1, 2, 3, 4, 6, 7, 8, 9, 10]


def test_a_gap_is_no_evidence_of_low_turnover():
    """Both cases from the review: the last contract ranks first until one close is missing."""
    names = NAMES[:11]
    steady = np.full((rules.WINDOW, 11), 1e6)
    steady[:, 10] = 2e6
    burst = np.full((rules.WINDOW, 11), 1e6)
    burst[:, 10] = 1e5
    burst[-1, 10] = 1e9
    for turnover, hour in ((steady, 0), (burst, -1)):
        close = np.ones_like(turnover)
        assert rules.rank(names, close, turnover)[0] == 10
        close[hour, 10] = np.nan
        with pytest.raises(rules.Hold, match=names[10]):
            rules.rank(names, close, turnover)


def test_rank_stops_when_bars_contradict_the_record():
    with pytest.raises(rules.Hold, match="record says otherwise"):
        rules.rank(NAMES, *window(np.arange(12, 0, -1) * 1e7), np.arange(12) == 5)


def test_records_exclude_only_a_shorter_life():
    hour = 1000
    life = {
        NAMES[0]: (280, None),  # listed as the window opens
        NAMES[1]: (281, None),
        NAMES[2]: (0, 1000),  # its last bar is the last of the window
        NAMES[3]: (0, 999),
        NAMES[4]: (0, 1200),  # the end is still ahead
        NAMES[5]: (1500, None),
    }
    history = study.History(NAMES, 2000, {}, life)
    assert np.flatnonzero(history.excluded(hour)).tolist() == [1, 3, 5]


def test_only_the_comparison_may_assume_and_it_writes_that_down(world):
    m, hour = world.m, world.first
    free = next(s for s in world.names if s != "BTCUSDT")
    other = study.History(world.names, m.hours, {})
    other.close, other.turnover = m.close.copy(), m.turnover.copy()
    column = other.column[free]
    other.close[: hour - 700, column] = np.nan
    with pytest.raises(rules.Hold, match=free):
        study.decide(other, hour)
    assumed: list = []
    assert free not in study.decide(other, hour, assumed)["top"]
    assert assumed == [(hour, free, "앞")]
    other.life[free] = (hour - 700, None)  # with a record there is nothing to assume
    assert free not in study.decide(other, hour)["top"]
    other.close[hour - 300, column] = np.nan
    del other.life[free]
    with pytest.raises(rules.Hold, match=free):
        study.decide(other, hour, [])  # a hole inside is never assumed away


def test_picks_leave_empty_places_in_cash():
    risk, drift = 0.02, [0.003, -0.001, 0.001, 0.002] + [-0.002] * 6
    table = np.column_stack([closes(29, risk, d) for d in drift])
    got = rules.strongest(NAMES[:10], table, 1.2)
    assert list(got) == [NAMES[0], NAMES[3], NAMES[2]]
    assert got[NAMES[0]] == pytest.approx(1.2 * 0.01 / 3 / risk)
    table = np.column_stack([closes(29, risk, d) for d in [0.003] + [-0.001] * 9])
    assert rules.strongest(NAMES[:10], table, 1.2) == {NAMES[0]: pytest.approx(0.2)}
    table = np.column_stack([closes(29, 0.001, 0.0005)] * 10)  # equal: turnover order, 1/6 cap
    assert rules.strongest(NAMES[:10], table, 2) == {n: pytest.approx(1 / 3) for n in NAMES[:3]}
    table[:, 9] = 7.0
    with pytest.raises(rules.Hold):
        rules.strongest(NAMES[:10], table, 1)


# --- costs and settlement times -------------------------------------------------------------


def test_cost_grades_change_exactly_at_the_limits():
    got = [rules.cost_rate(x) for x in (2e8, 2e8 - 1, 5e7, 5e7 - 1, 2e7, 2e7 - 1, 0)]
    slip = [0.0005, 0.001, 0.001, 0.0015, 0.0015, 0.0025, 0.0025]
    assert got == pytest.approx([0.00055 + s for s in slip])
    assert rules.cost_rate(2e8, 2) == pytest.approx(0.00155)  # the fee is not doubled
    with pytest.raises(rules.Hold):
        rules.cost_rate(float("nan"))


def test_settlement_times():
    rules.check_schedule(range(0, 200, 8), 0, 190)
    # 8 hours, then hourly, then three hours to reach the 4-hour grid
    rules.check_schedule([0, 8, 16, 17, 18, 19, 20, 21, 24, 28, 32], 0, 33)
    for times, reason in (
        ([0, 8, 24], "00/08/16"),
        ([0, 8, 8, 16, 24], "repeated"),
        ([0, 4, 8, 16, 20, 24], "between two others"),
        ([0, 1, 2, 4, 5, 6, 7, 8, 16, 24], "between two others"),
    ):
        with pytest.raises(rules.Hold, match=reason):
            rules.check_schedule(times, 0, 24)


# --- ledger ---------------------------------------------------------------------------------


class Fake:
    """Bars by (symbol, hour); 300M daily turnover, so one side costs 0.105%."""

    def __init__(self, bars: dict[str, list[Any]], rates: Any = (), gone: Any = ()) -> None:
        self.bars, self.rates, self.gone = bars, dict(rates), set(gone)

    def bar(self, symbol, hour):
        rows = self.bars[symbol]
        return rows[hour] if hour < len(rows) else None

    def funding(self, symbol, hour):
        return self.rates.get((symbol, hour))

    def daily_turnover(self, symbol, hour):
        return 3e8

    def delisted(self, symbol, hour):
        return symbol in self.gone


COST = 0.00105


def test_price_then_funding_then_costs():
    m = Fake({"A": [(100, 110, 95, 104), (105, 106, 103, 105)]}, {("A", 1): 0.001})
    book = rules.Ledger(1.0, 0)
    book.rebalance(m, {"A": 0.5})
    assert book.quantity == {"A": 0.005}  # from the equity before costs
    assert book.equity == pytest.approx(1 - 0.5 * COST)
    assert book.worst(m) == pytest.approx(book.equity - 0.005 * 5)
    before = book.equity
    book.settle(m, 1)
    paid = 0.005 * 104 * 0.001  # a long pays a positive rate, on the last close
    assert book.equity == pytest.approx(before + 0.005 * 5 - paid)
    assert book.funding == pytest.approx(-paid)


def test_short_receives_funding_and_fears_the_high():
    m = Fake({"A": [(100, 110, 95, 104), (105, 106, 103, 105)]}, {("A", 1): 0.001})
    book = rules.Ledger(1.0, 0)
    book.rebalance(m, {"A": -0.5})
    assert book.worst(m) == pytest.approx(book.equity - 0.005 * 10)
    book.settle(m, 1)
    assert book.funding == pytest.approx(0.005 * 104 * 0.001)


def test_reversal_pays_for_both_sides_and_small_drift_costs_too():
    m = Fake({"A": [(100, 100, 100, 100), (100, 100, 100, 100), (110, 110, 110, 110)]})
    book = rules.Ledger(1.0, 0)
    book.rebalance(m, {"A": 0.5})
    book.settle(m, 1)
    e = book.equity
    book.rebalance(m, {"A": -0.5})
    assert book.equity == pytest.approx(e - (0.5 + 0.5 * e) * COST)
    book.settle(m, 2)
    fees = book.fees
    book.rebalance(m, {"A": -0.5})  # same target, but the price moved
    assert book.fees > fees


def test_a_boundary_is_settled_once_and_in_order():
    m = Fake({"A": [(100, 100, 100, 100)] * 4})
    book = rules.Ledger(1.0, 0)
    book.settle(m, 1)
    for hour in (1, 0, 3):
        with pytest.raises(rules.Hold, match="expected hour 2"):
            book.settle(m, hour)


def test_delisting_needs_evidence_and_costs_two_percent():
    bars = {"A": [(100, 101, 98, 99)], "B": [(100, 101, 98, 99)]}
    for sign in (1, -1):
        book = rules.Ledger(1.0, 0, {"A": 0.005 * sign})
        with pytest.raises(rules.Hold, match="no delisting record"):
            book.settle(Fake(bars), 1)
        assert (book.equity, book.hour, book.quantity) == (1.0, 0, {"A": 0.005 * sign})
        book.settle(Fake(bars, gone="A"), 1)
        assert book.equity == pytest.approx(1 - sign * 0.005 - 0.005 * 99 * 0.02)
        assert book.quantity == {} and book.fees == 0


@pytest.mark.parametrize("bar", [(100, 90, 80, 85), (100, 110, 0, 105), (100, 110, 101, 105)])
def test_invalid_bars_and_an_empty_ledger_stop(bar):
    with pytest.raises(rules.Hold, match="invalid bar"):
        rules.Ledger(1.0, 0).rebalance(Fake({"A": [bar]}), {"A": 0.1})
    crash = Fake({"A": [(100, 100, 40, 40), (40, 40, 40, 40)]})
    with pytest.raises(rules.Hold, match="no money left"):
        rules.Ledger(1.0, 0, {"A": 0.02}).settle(crash, 1)


def test_drawdown_uses_boundary_peaks_and_the_worse_of_two_lows():
    fall = rules.Drawdown(1.0)
    fall.low(0.95)
    fall.boundary(1.1)
    fall.low(1.045)
    assert fall.deepest == pytest.approx(0.05)
    fall.boundary(0.99)
    assert (fall.deepest, fall.peak) == (pytest.approx(0.1), 1.1)


# --- whole replay on generated prices -------------------------------------------------------


@pytest.fixture(scope="module")
def world() -> SimpleNamespace:
    """Twelve contracts with D120's four among them, 100 days before a few traded weeks."""
    names = sorted([*NAMES[:8], *study.rec.COINS])
    first, weeks = 100 * 24, 3
    hours = first + weeks * study.WEEK + 2
    rng = np.random.default_rng(3)
    c = 100 * np.exp(rng.normal(0.0001, 0.008, (hours, 12)).cumsum(0))
    o = np.r_[np.full((1, 12), 100.0), c[:-1]]
    h, low = np.maximum(o, c) * 1.002, np.minimum(o, c) * 0.998
    m = study.History(names, hours, {})
    m.close, m.turnover = c, rng.uniform(1e6, 2e7, (hours, 12))
    for j, s in enumerate(names):
        m.bars[s] = np.column_stack([o[:, j], h[:, j], low[:, j], c[:, j]])
        m.rates[s] = {t: float(rng.normal(0, 1e-4)) for t in range(0, hours, 8)}
    decisions = [study.decide(m, first + i * study.WEEK) for i in range(weeks)]
    base = rng.choice([0, 0.12, -0.24], (hours, 4))
    base[:first] = 0  # nothing is held from decisions before the start
    end = first + weeks * study.WEEK + 1
    return SimpleNamespace(names=names, m=m, weeks=decisions, base=base, first=first, end=end)


def confidence(world):
    return lambda hour, factor: study.delayed(world.base, 0, hour, factor)


def test_replay_matches_a_separate_dense_calculation(world):
    """Weights, costs and marks once more, as arrays instead of a ledger."""
    m, names = world.m, world.names
    o, h, low, c = (np.column_stack([m.bars[s][:, k] for s in names]) for k in range(4))
    rates = np.array([[m.rates[s].get(t, 0.0) for s in names] for t in range(m.hours)])
    slot = [names.index(s) for s in study.rec.COINS]
    money, q = np.array([0.5, 0.5]), np.zeros((2, 12))
    values, peak, deepest = [1.0], 1.0, 0.0
    for t in range(world.first + 1, world.end + 1):
        if t > world.first + 1:
            money = money + q @ (o[t] - o[t - 1]) - q @ (c[t - 1] * rates[t])
            deepest = max(deepest, 1 - money.sum() / peak)
            peak = max(peak, money.sum())
            values.append(money.sum())
        week = world.weeks[min((t - world.first - 1) // study.WEEK, 2)]
        new = q * 0
        if t < world.end:
            if t == week["hour"] + 1:
                for s, w in week["weights"].items():
                    new[0, names.index(s)] = money[0] * w / o[t, names.index(s)]
            else:
                new[0] = q[0]
            new[1, slot] = money[1] * world.base[t - 1] * week["factor"] / o[t, slot]
        day = m.turnover[t - 721 : t - 1].sum(0) / 30
        slip = np.select([day >= 2e8, day >= 5e7, day >= 2e7], [0.0005, 0.001, 0.0015], 0.0025)
        money = money - (np.abs(new - q) * o[t] * (0.00055 + slip)).sum(1)
        q = new
        lowest = money.sum() + np.where(q > 0, q * (low[t] - o[t]), q * (h[t] - o[t])).sum()
        deepest = max(deepest, 1 - lowest / peak)
    values[-1] = money.sum()
    got = study.replay(m, world.weeks, world.end, confidence(world))
    np.testing.assert_allclose(got["values"], values, rtol=0, atol=1e-12)
    assert got["mdd"] == pytest.approx(deepest, abs=1e-12)
    assert any(w["weights"] for w in world.weeks) and got["funding"] != 0


def test_decisions_use_nothing_after_monday_midnight(world):
    for week in world.weeks:
        for value in (np.nan, 1e9):
            other = study.History(world.names, world.m.hours, {})
            other.close, other.turnover = world.m.close.copy(), world.m.turnover.copy()
            other.close[week["hour"] :] = other.turnover[week["hour"] :] = value
            assert study.decide(other, week["hour"]) == week
        other.close[week["hour"] - 1] *= 1.5  # the last closed bar does count
        assert study.decide(other, week["hour"])["factor"] != week["factor"]


def test_confidence_is_one_hour_late_and_changes_size_on_monday(world):
    base = np.zeros((400, 4))
    base[200:206, 1] = 0.12
    row = [study.delayed(base, 0, t, 1.5)["ETHUSDT"] for t in range(199, 208)]
    assert row == pytest.approx([0, 0] + [0.18] * 6 + [0])
    seen = {}

    def spy(hour, factor):
        seen[hour] = factor
        return {}

    study.replay(world.m, world.weeks, world.end, spy)
    monday = world.weeks[1]["hour"]
    assert seen[monday] == world.weeks[0]["factor"]
    assert seen[monday + 1] == world.weeks[1]["factor"]


def test_everything_is_sold_at_the_end(world):
    got = study.replay(world.m, world.weeks, world.end, confidence(world))
    longer = study.replay(world.m, world.weeks, world.end - 1, confidence(world))
    assert len(got["values"]) == world.end - world.first
    assert got["fees"] > longer["fees"]
    twice = study.replay(world.m, world.weeks, world.end, confidence(world), 2)
    assert twice["values"][-1] < got["values"][-1]


def test_restart_from_saved_state_gives_the_same_numbers(world):
    def run(stop_at):
        start = world.first + 1
        account, factor = rules.Account.start(start), 0.0
        weeks = {w["hour"] + 1: w for w in world.weeks}
        for hour in range(start, world.end):
            if hour > start:
                account.settle(world.m, hour)
            week = weeks.get(hour)
            factor = week["factor"] if week else factor
            targets = study.delayed(world.base, 0, hour, factor)
            account.trade(world.m, week["weights"] if week else None, targets)
            if hour in stop_at:
                account = rules.Account.load(json.loads(json.dumps(account.dump())))
        return account.dump()

    assert run(()) == run(range(world.first, world.end, 5))


# --- D120's own weights ---------------------------------------------------------------------


def test_first_day_fills_six_slots_and_refits_ignore_the_future():
    days, first = 260, "2018-01-20"
    begin = study.rec.hours_since_origin(first)
    rng = np.random.default_rng(5)
    c = 100 * np.exp(rng.normal(0, 0.006, (days * 24, 4)).cumsum(0))
    o = np.r_[np.full((1, 4), 100.0), c[:-1]]
    m = {"o": o, "h": np.maximum(o, c), "l": np.minimum(o, c), "c": c, "f": np.zeros_like(c)}
    live = np.zeros(4, int)
    base = study.confidence_base(m | {"live": live}, first)
    assert not base[:begin].any() and base[begin:].any()
    # each of the first six decisions can add at most a sixth of 0.72
    gross = np.abs(base[begin : begin + 24 : 4]).sum(1)
    assert (gross <= 0.72 * np.arange(1, 7) / 6 + 1e-12).all()
    quarter = study.rec.hours_since_origin("2018-04-01") - 1
    cut = quarter + 24 * 7 + 1  # a week after a refit
    early = {k: v[:cut] for k, v in m.items()} | {"live": live}
    np.testing.assert_array_equal(study.confidence_base(early, first), base[:cut])


# --- comparison -----------------------------------------------------------------------------


@pytest.fixture
def published(tmp_path):
    """Small exploration files and the matching results."""
    weeks = [
        {"hour": study.FIRST, "factor": 0.5, "top": ["A", "B"], "weights": {"A": 0.1}},
        {"hour": study.FIRST + 168, "factor": 0.6, "top": ["A", "B"], "weights": {}},
    ]
    (tmp_path / "allocations.csv").write_text(
        "monday_utc,factor,top10,relative_strength_scaled_weights\n"
        "2022-02-07,0.5,A B,A=0.1\n2022-02-14,0.6,A B,\n"
    )
    rows = "2022-02-07,1.0\n2022-02-14,1.1\n2022-02-21,1.2\n"
    (tmp_path / "follow-weekly.csv").write_text("UTC 01:00,유동 비중\n" + rows, encoding="utf-8")
    names = [*study.PUBLISHED, *study.INFORMAL]
    figures = {k: {n: k + i / 7 for i, n in enumerate(names)} for k in (1, 2)}

    def table(drop_row=0, drop=None, change=None):
        kept = [n for n in names if n != drop]
        lines = [",".join(["방식", "슬리피지배수", *kept])]
        for k in (1, 2):
            if k != drop_row:
                cells = [f"{figures[k][n] + 1e-4 * ((k, n) == change):.4f}" for n in kept]
                lines.append(",".join(["유동 비중", str(k), *cells]))
        (tmp_path / "follow.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")

    values = np.ones(337)
    values[168], values[336] = 1.1, 1.2
    table()

    def compare():
        return study.compare(tmp_path, weeks, {1: {"values": values}}, figures)

    return SimpleNamespace(folder=tmp_path, weeks=weeks, values=values, table=table, go=compare)


def test_comparison_reports_the_first_difference(published):
    good = published.go()
    assert good["failures"] == [] and good["published_checked"] == 22
    published.values[168:] += 1e-6
    bad = published.go()
    assert len(bad["failures"]) == 1 and "2022-02-14" in bad["failures"][0]
    published.weeks[1]["top"] = ["B", "A"]
    assert "ranking or picks differ on 2022-02-14" in published.go()["failures"]


@pytest.mark.parametrize("name", study.PUBLISHED)
def test_comparison_needs_every_published_figure(published, name):
    for times in (1, 2):
        published.table(change=(times, name))
        [failure] = published.go()["failures"]
        assert failure.startswith(f"x{times} {name}:")
    published.table(drop=name)
    with pytest.raises(SystemExit, match="columns"):
        published.go()


@pytest.mark.parametrize("times", [1, 2])
def test_comparison_needs_both_rows_and_the_same_dates(published, times):
    published.table(drop_row=times)
    with pytest.raises(SystemExit, match="one row for each slippage"):
        published.go()
    published.table()
    weekly = published.folder / "follow-weekly.csv"
    text = weekly.read_text(encoding="utf-8")
    weekly.write_text(text.replace("2022-02-14", "2022-02-15"), encoding="utf-8")
    with pytest.raises(SystemExit, match="another date"):
        published.go()


def test_second_half_from_a_new_peak_and_as_a_fresh_start(world):
    values, lows = np.array([1.0, 2.0, 1.5, 1.6, 1.4]), np.array([0.9, 1.4, 1.45, 1.52])
    assert study.deepest_fall(values, lows) == pytest.approx(0.3)
    assert study.deepest_fall(values[2:], lows[2:]) == pytest.approx(1 - 1.4 / 1.6)
    whole = study.replay(world.m, world.weeks, world.end, confidence(world))
    assert study.deepest_fall(whole["values"], whole["lows"]) == pytest.approx(whole["mdd"])
    fresh = study.replay(world.m, world.weeks[1:], world.end, confidence(world))
    assert fresh["values"][0] == 1 and fresh["ledgers"][0] == (0.5, 0.5)
    figures = study.summary(whole, fresh, study.WEEK)
    n = len(fresh["values"]) - 1
    assert figures["후반새출발연복리%"] == pytest.approx(100 * study.yearly(fresh["values"][-1], n))
    assert figures["후반새출발낙폭%"] == 100 * fresh["mdd"]
    assert figures["후반최대낙폭%"] == pytest.approx(
        100 * study.deepest_fall(whole["values"][study.WEEK :], whole["lows"][study.WEEK :])
    )
    both = figures["하나라도보유시간%"]
    assert figures["평균운용시간%"] <= both <= 2 * figures["평균운용시간%"]


def test_tool_refuses_other_inputs(tmp_path):
    (tmp_path / "d98-design.sqlite").write_bytes(b"other")
    with pytest.raises(SystemExit, match="not the registered input"):
        study.check_inputs(tmp_path)


def test_rule_source_is_the_one_the_specification_names():
    assert study.git_blob(Path(study.rec.__file__)) == study.RULE_BLOB
