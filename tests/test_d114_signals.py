"""D114 PR 2: sessions, EMA, setups, breakouts, order prices, D99 grade, funding budget."""

import json
import random
from collections import Counter
from decimal import localcontext
from fractions import Fraction
from pathlib import Path

import pytest
from d114_fixtures import evidence
from d114_strategy_fixtures import (
    DEEP,
    LAUNCH,
    TINY,
    A,
    D,
    Memory,
    bar,
    contract,
    session,
    spec,
    walk,
)

from richletsgo.research.d114.budget import expected_settlements, funding_budget
from richletsgo.research.d114.contracts import Contract, ContractId
from richletsgo.research.d114.evidence import FundingChange
from richletsgo.research.d114.model import CONTEXT, Order, Signal, sessions
from richletsgo.research.d114.rules import (
    COIN,
    DAY,
    FIVE,
    HOUR,
    STOCK,
    InputError,
    Market,
    epoch,
)
from richletsgo.research.d114.signals import (
    Windows,
    _setup,
    ema,
    price_order,
    scan,
    slippage,
    trend,
)

ROOT = Path(__file__).resolve().parents[1]
W = epoch("2024-03-04")


def regular():
    table = json.loads((ROOT / "docs/reports/D103-sessions.json").read_text(encoding="utf-8"))
    return table["calendars"]["XNYS"]


# --- sessions --------------------------------------------------------------------------------


def test_stock_sessions_match_the_registered_counts_and_stay_outside_the_seal():
    counts = []
    for segment in STOCK.segments:
        found = sessions(STOCK, segment, regular())
        traded = [s for s in found if segment.trade[0] <= s.day < segment.trade[1]]
        counts.append((len(found) - len(traded), len(traded)))
        assert all(segment.data[0] <= s.start < s.end <= segment.data[1] for s in found)
    assert counts == [(24, 68), (21, 6)]
    second = sessions(STOCK, STOCK.segments[1], regular())
    preparing = [s for s in second if s.day < STOCK.segments[1].trade[0]]
    assert sum((s.end - s.start) // HOUR for s in preparing) == 123
    early = [s for s in second if s.end - s.start == 3 * HOUR + 30 * 60_000]
    assert [s.day for s in early] == [epoch("2026-11-27")]
    assert early[0].flat == early[0].end - FIVE
    # New York 09:30 is 13:30 UTC in summer and 14:30 UTC in winter.
    first = sessions(STOCK, STOCK.segments[0], regular())[0]
    assert (first.start - first.day, second[0].start - second[0].day) == (
        13 * HOUR + HOUR // 2,
        14 * HOUR + HOUR // 2,
    )


def test_coin_sessions_are_utc_days_closed_at_2355():
    found = sessions(COIN, COIN.segments[0], [])
    assert found[0].start == epoch("2021-11-01") and found[-1].end == epoch("2026-10-01")
    assert found[0].flat == found[0].start + DAY - FIVE


# --- moving average --------------------------------------------------------------------------


def exact_ema(closes, n):
    alpha = Fraction(2, n + 1)
    value = sum(map(Fraction, closes[:n])) / n
    for close in closes[n:]:
        value = alpha * Fraction(close) + (1 - alpha) * value
    return value


def test_ema_uses_the_first_n_closes_as_its_seed():
    source = random.Random(5)
    closes = [D(source.randrange(5000, 15000)) / 100 for _ in range(120)]
    with localcontext(CONTEXT):
        for n in (20, 50):
            assert abs(Fraction(ema(closes, n)) - exact_ema(closes, n)) < Fraction(1, 10**40)
        assert ema([D(7)] * 120, 20) == 7


def test_trend_needs_strict_order_of_close_and_both_averages():
    with localcontext(CONTEXT):
        rising = [D(100 + i) for i in range(120)]
        assert trend(rising) == 1 and trend(rising[::-1]) == -1
        assert trend([D(100)] * 120) == 0
        assert trend([*rising[:-1], D(150)]) == 0  # fell under both averages, which still rise


# --- scan against an independent reading of the rules ------------------------------------------


def naive(bars, days, judged):
    """Plain restatement of common rules 4.1 and 4.2 over whole lists, with exact fractions."""
    quarters, hours = [], []  # (end, high, low, close)
    for day in days:
        for width, target in ((15, quarters), (60, hours)):
            step = width * 60_000
            for start in range(day.start, day.end - step + 1, step):
                parts = [bars.get(t) for t in range(start, start + step, FIVE)]
                if all(parts):
                    target.append(
                        (
                            start + step,
                            max(p[1] for p in parts),
                            min(p[2] for p in parts),
                            parts[-1][3],
                        )
                    )

    def side_at(t):
        window = [h[3] for h in hours if h[0] <= t][-120:]
        if len(window) < 120:
            return 0
        fast, slow, close = exact_ema(window, 20), exact_ema(window, 50), Fraction(window[-1])
        return (close > fast > slow) - (close < fast < slow)

    found = []
    for i, (end, high, low, close) in enumerate(quarters):
        day = next(d for d in days if d.start < end <= d.end)
        if day not in judged or end == day.end or i < 119:
            continue
        side = side_at(end)
        average = exact_ema([q[3] for q in quarters[i - 119 : i + 1]], 20)
        if side > 0 and not low <= average < close or side < 0 and not high >= average > close:
            continue
        if side == 0:
            continue
        for t in range(end, end + 3 * FIVE, FIVE):
            five = bars.get(t)
            if five is None:
                break
            if five[3] > high if side > 0 else five[3] < low:
                if side_at(t + FIVE) == side:
                    found.append((side, end, t + FIVE, high, low, five[3]))
                break
    return found


def scanned(bars, market, days, weeks, proof, tick="0.01"):
    feed = Memory()
    feed.prices[A] = bars
    start, end = min(bars), max(bars) + FIVE
    return scan(
        contract(), [(start, end)], weeks, lambda _: days, market, proof, feed, spec(tickSize=tick)
    )


def breakouts(result):
    rows = [o.signal for o in result.orders] + [r.signal for r in result.rejects]
    return sorted(
        ((s.side, s.setup, s.at, s.high, s.low, s.reference) for s in rows), key=lambda r: r[2]
    )


@pytest.mark.parametrize("seed", range(4))
def test_scan_agrees_with_a_naive_reading_on_random_coin_days(seed):
    days = sessions(TINY, TINY.segments[0], [])[33:43]
    bars = walk(seed, days[0].start, days[-1].end)
    halts = []
    if seed % 2:  # an announced halt crossing several fifteen-minute bars
        gap = W + 9 * HOUR + 7 * FIVE
        halts = [{"symbol": A.symbol, "launch": LAUNCH, "notice": "n", "start": gap}]
        halts[0]["end"] = gap + 11 * FIVE
        served = bars
        bars = {t: b for t, b in bars.items() if not gap <= t < gap + 11 * FIVE}
        # Bars served during the halt change nothing.
        proof = evidence(TINY, halts=halts)
        assert scanned(served, TINY, days, [(0, W, 1)], proof) == scanned(
            bars, TINY, days, [(0, W, 1)], proof
        )
    result = scanned(bars, TINY, days, [(0, W, 1)], evidence(TINY, halts=halts))
    expected = naive(bars, days, [d for d in days if d.day >= W])
    assert expected and breakouts(result) == expected
    counts = result.counts
    assert counts["quarters"] == 95 * 3
    assert counts["setups"] == (
        counts["breakouts"]
        + counts["trend_lost_at_breakout"]
        + counts["no_breakout"]
        + counts["setup_dropped_by_halt"]
    )


@pytest.mark.parametrize(
    "low,high,close,found",
    [
        # 119 closes at 100 and one at 121 put the average at exactly 102.
        ("102", "121", "121", True),
        ("102.01", "121", "121", False),
        # All closes at 100: a close on the average itself is no recovery.
        ("99", "100", "100", False),
    ],
)
@pytest.mark.parametrize("side", [1, -1])
def test_pullback_may_touch_the_average_but_must_close_beyond_it(side, low, high, close, found):
    def turn(value):
        return D(value) if side > 0 else 200 - D(value)

    windows = Windows()
    windows.quarters.extend([D(100)] * 119 + [turn(close)])
    windows.hours.extend([D(100)] * 120)
    windows.trend = side
    ends = sorted((turn(low), turn(high)))
    with localcontext(CONTEXT):
        setup = _setup((turn(low), ends[1], ends[0], turn(close)), W, windows, Counter())
    assert (setup is not None) == found
    assert setup is None or (setup.side, setup.high, setup.low) == (side, ends[1], ends[0])


def test_a_trend_lost_before_the_breakout_uses_up_the_setup():
    days = sessions(TINY, TINY.segments[0], [])[33:47]
    bars = walk(609, days[0].start, days[-1].end, move=0.006)
    result = scanned(bars, TINY, days, [(0, W, 1)], evidence(TINY))
    assert result.counts["trend_lost_at_breakout"] > 0
    assert breakouts(result) == naive(bars, days, [d for d in days if d.day >= W])


def test_scan_agrees_with_a_naive_reading_on_regular_stock_sessions():
    market = Market("stock", STOCK.segments, 20)
    days = sessions(market, market.segments[1], regular())
    bars = {}
    for number, day in enumerate(days):
        bars |= walk(100 + number, day.start, day.end, first=100.0 + number / 2)
    # Prices outside the regular session exist and must never matter.
    noise = {t: bar("1", "9999", "1", "9999") for t in range(days[0].end, days[1].start, FIVE)}
    feed = Memory()
    feed.prices[A] = bars | noise
    span = market.segments[1].data
    weeks = [(1, epoch("2026-12-14"), 1), (1, epoch("2026-12-21"), 1)]
    result = scan(
        contract(),
        [span],
        weeks,
        lambda _: days,
        market,
        evidence(market),
        feed,
        spec(),
    )
    judged = [d for d in days if d.day >= market.segments[1].trade[0]]
    assert len(judged) == 6
    assert breakouts(result) == naive(bars, days, judged) != []


def test_mirrored_prices_give_mirrored_signals():
    days = sessions(TINY, TINY.segments[0], [])[33:43]
    bars = walk(9, days[0].start, days[-1].end)
    mirror = {t: (400 - o, 400 - low, 400 - h, 400 - c) for t, (o, h, low, c) in bars.items()}
    plain = breakouts(scanned(bars, TINY, days, [(0, W, 1)], evidence(TINY)))
    other = breakouts(scanned(mirror, TINY, days, [(0, W, 1)], evidence(TINY)))
    assert plain and [(-s, a, b) for s, a, b, *_ in plain] == [(s, a, b) for s, a, b, *_ in other]


@pytest.mark.parametrize("hours,ready", [(120, True), (119, False)])
def test_signals_wait_for_120_whole_hours(hours, ready):
    # The first judged quarter ends at 00:15, when the hours before midnight are complete.
    days = sessions(TINY, TINY.segments[0], [])[33:41]
    bars = walk(3, W - hours * HOUR, days[-1].end)
    result = scanned(bars, TINY, days, [(0, W, 1)], evidence(TINY))
    # With 119 hours the three quarters before 01:00 are not judged.
    assert result.counts["not_ready"] == (0 if ready else 3)


def test_only_selected_weeks_are_judged_and_a_new_span_starts_over():
    days = sessions(TINY, TINY.segments[0], [])
    bars = walk(3, days[0].start, days[-1].end)
    feed = Memory()
    feed.prices[A] = bars

    def judged(spans, weeks):
        return scan(
            contract(), spans, weeks, lambda _: days, TINY, evidence(TINY), feed, spec()
        ).counts

    whole = (days[0].start, days[-1].end)
    assert judged([whole], [])["quarters"] == 0
    assert judged([whole], [(0, W, 1)])["quarters"] == 7 * 95
    # Preparation weeks of the data window are never evaluated even if listed.
    assert judged([whole], [(0, W - 7 * DAY, 1)])["quarters"] == 0
    broken = [(days[0].start, W - 10 * DAY), (W - 2 * DAY, days[-1].end)]
    assert judged(broken, [(0, W, 1)])["not_ready"] > 0


def test_an_unproven_missing_bar_stops_the_scan():
    days = sessions(TINY, TINY.segments[0], [])[33:41]
    bars = walk(3, days[0].start, days[-1].end)
    del bars[W + HOUR]
    with pytest.raises(InputError, match="unproven missing bar"):
        scanned(bars, TINY, days, [(0, W, 1)], evidence(TINY))


# --- order prices ----------------------------------------------------------------------------


def signal(at=W + HOUR, side=1, high="101", low="99", reference="101.5", day=None):
    owner = day or session()
    return Signal(A, 0, W, 1, side, at - FIVE, at, owner, D(high), D(low), D(reference))


def priced(sig, entry, feed=None, proof=None, tick="0.01", owner=None):
    feed = feed or Memory()
    return price_order(
        sig, owner or contract(), entry, TINY, proof or evidence(TINY), feed, spec(tickSize=tick)
    )


def test_stop_is_one_tick_outside_and_target_rounds_towards_the_entry():
    found = priced(signal(low="95.07"), bar("100.03"), tick="0.05")
    assert isinstance(found, Order)
    assert (found.stop, found.distance) == (D("95.00"), D("5.03"))
    assert found.target == D("110.05")  # 110.09 down to the grid
    found = priced(signal(side=-1, high="104.93"), bar("99.97"), tick="0.05")
    assert (found.stop, found.distance) == (D("105.00"), D("5.03"))
    assert found.target == D("89.95")  # 89.91 up to the grid


@pytest.mark.parametrize(
    "side,entry,reason",
    [
        (1, "98.99", "stop_crossed"),
        (1, "98.5", "stop_crossed"),
        (-1, "101.01", "stop_crossed"),
        (-1, "102", "stop_crossed"),
    ],
)
def test_an_open_at_or_beyond_the_stop_is_refused(side, entry, reason):
    assert priced(signal(side=side), bar(entry)).reason == reason


def test_prices_that_leave_the_positive_range_are_refused():
    assert priced(signal(low="0.01"), bar("5")).reason == "invalid_price"
    assert priced(signal(side=-1, high="150"), bar("60")).reason == "invalid_price"
    # The rounded target may not fall back onto the entry.
    assert priced(signal(low="99.5"), bar("98.1"), tick="1").reason == "invalid_price"


@pytest.mark.parametrize("minute,reason", [(23 * 60 + 50, None), (23 * 60 + 55, "late")])
def test_entries_end_before_the_forced_exit(minute, reason):
    found = priced(signal(W + minute * 60_000, low="95"), bar("100"))
    assert getattr(found, "reason", None) == reason


@pytest.mark.parametrize(
    "start,end,reason",
    [
        (0, FIVE, "halted"),
        (60_000, 120_000, "halted"),  # part of the entry bar
        (-FIVE, 0, None),  # over exactly at the entry
        (FIVE, 2 * FIVE, None),
    ],
)
def test_a_bar_served_during_a_halt_is_no_entry(start, end, reason):
    at = W + HOUR
    halts = [
        {"symbol": A.symbol, "launch": LAUNCH, "notice": "n", "start": at + start, "end": at + end}
    ]
    found = priced(signal(low="95"), bar("100"), proof=evidence(TINY, halts=halts))
    assert getattr(found, "reason", None) == reason


def test_a_bar_without_volume_is_an_ordinary_bar():
    """The feed has no volume at all: only an announced halt can take a served bar away."""
    assert isinstance(priced(signal(low="95"), bar("100")), Order)


def test_a_missing_entry_bar_is_not_replaced_by_the_next_one():
    assert priced(signal(), None).reason == "halted"


def test_cost_filter_accepts_exactly_thirty_percent():
    # Round trip 0.21% of 100 is 0.21, so D = 0.70 is the boundary.
    ok = priced(signal(low="99.31"), bar("100"))
    assert ok.distance == D("0.70") and ok.cost == D("0.21")
    refused = priced(signal(low="99.32"), bar("100"))
    assert (refused.reason, refused.order.distance) == ("cost", D("0.69"))


@pytest.mark.parametrize(
    "daily,expected",
    [
        ("4999999.99", None),
        ("5000000", "0.0025"),
        ("19999999.99", "0.0025"),
        ("20000000", "0.0015"),
        ("50000000", "0.0010"),
        ("199999999.99", "0.0010"),
        ("200000000", "0.0005"),
    ],
)
def test_grade_boundaries(daily, expected):
    assert slippage(D(daily)) == (None if expected is None else D(expected))


def test_grade_reads_720_hours_before_the_previous_full_day():
    hour = W + 14 * HOUR

    def turnover(at, changed=None, value="0"):
        feed = Memory()
        if changed is not None:
            feed.turnover[A] = {changed: value}
        return priced(signal(at, low="95"), bar("100"), feed).turnover

    full = D(DEEP) * 24
    assert turnover(hour) == turnover(hour + 35 * 60_000) == turnover(hour + 55 * 60_000) == full
    for changed, seen in (
        (hour - 31 * DAY - HOUR, False),
        (hour - 31 * DAY, True),
        (hour - DAY - HOUR, True),
        (hour - DAY, False),
        (hour - HOUR, False),
    ):
        assert (turnover(hour + 55 * 60_000, changed) != full) is seen
    # The next whole hour moves the window by exactly one hour.
    assert turnover(hour + HOUR, hour - DAY) != full
    assert turnover(hour + HOUR, hour - 31 * DAY) == full
    with pytest.raises(InputError):
        turnover(hour, hour - 5 * DAY, None)


def test_a_young_contract_lacks_grade_history_instead_of_failing():
    young = ContractId("SYNAUSDT", W + HOUR - 31 * DAY + 1)
    found = priced(signal(low="95"), bar("100"), owner=Contract(young, "SYNA"))
    assert found.reason == "short_history"
    exact = Contract(ContractId("SYNAUSDT", W + HOUR - 31 * DAY), "SYNA")
    assert isinstance(priced(signal(low="95"), bar("100"), owner=exact), Order)
    thin = Memory()
    thin.default_turnover = "208333"
    assert priced(signal(low="95"), bar("100"), thin).reason == "low_turnover"


# --- funding budget --------------------------------------------------------------------------

T = W + 9 * HOUR
FLAT = W + DAY - FIVE


def hours(*values):
    return [W + v * HOUR for v in values]


def change(published, effective, interval, first):
    return FundingChange(
        W + published * HOUR, W + effective * HOUR, interval * HOUR, W + first * HOUR
    )


@pytest.mark.parametrize(
    "past,changes,at,expected",
    [
        ((0, 8), (), 9, (16,)),
        ((0, 4), (), 5, (8, 12, 16, 20)),
        ((-8, 0), (), 8, (16,)),  # the settlement at the entry itself is not counted
        ((8,), (), 9, None),
        ((), (), 9, None),
        # Announced before the signal: old rhythm to the change, new rhythm after it.
        ((0, 8), (change(5, 16, 4, 20),), 9, (16, 20)),
        ((0, 8), (change(5, 12, 1, 13),), 9, tuple(range(13, 24))),
        # Published at or after the signal: unknown.
        ((0, 8), (change(9, 12, 1, 13),), 9, (16,)),
        # Already effective, too few settlements to show the new interval.
        ((0, 8), (change(5, 8, 2, 10),), 9, (10, 12, 14, 16, 18, 20, 22)),
        ((8, 10), (change(5, 8, 2, 10),), 11, (12, 14, 16, 18, 20, 22)),
        ((10, 12), (change(5, 8, 2, 10),), 13, (14, 16, 18, 20, 22)),
        ((), (change(5, 8, 8, 16),), 9, (16,)),
        # Two announced changes one after the other.
        ((0, 8), (change(5, 12, 4, 16), change(5, 20, 1, 21)), 9, (16, 20, 21, 22, 23)),
    ],
)
def test_expected_settlements_use_only_what_was_known(past, changes, at, expected):
    found = expected_settlements(hours(*past), changes, W + at * HOUR, FLAT)
    assert found == (None if expected is None else tuple(hours(*expected)))


HOURLY = change(-1, 0, 1, 0)


@pytest.mark.parametrize(
    "past,changes,halts,at,expected",
    [
        # Codex's example: the 01:00 settlement was halted, so 00 to 02 is no two-hour interval.
        ((0, 2), (HOURLY,), ((1, 1.1),), 2.1, (3, 4, 5, 6)),
        ((0, 2, 3), (HOURLY,), ((1, 1.1),), 3.1, (4, 5, 6)),
        # Several settlements in a row, and one after a normal pair.
        ((0, 1, 4), (HOURLY,), ((2, 3.5),), 4.1, (5, 6)),
        # A halt between two settlements that skipped none leaves the pair valid.
        ((0, 1), (HOURLY,), ((0.2, 0.8),), 1.1, (2, 3, 4, 5, 6)),
        # Not announced yet: the interval really seen, two hours, is used from its first pair on.
        ((0, 1, 3), (HOURLY, change(5, 1, 2, 3)), (), 3.1, (5,)),
        # ... and a halted settlement of that interval does not lengthen it either.
        ((0, 1, 2, 4, 8), (HOURLY,), ((6, 6.1),), 8.1, (10, 12)),
        # The same without any announcement.
        ((0, 1, 2, 4), (), ((3, 3.1),), 4.1, (5, 6)),
        ((0, 1, 2, 4), (), (), 4.1, (6,)),
        # A halt over a settlement that did happen skipped nothing.
        ((0, 1, 3), (HOURLY,), ((2.5, 3.5),), 3.6, (5,)),
        ((0, 2), (), ((2, 2.1),), 2.2, (4, 6)),
        # Nothing before the halted gap shows an interval.
        ((0, 2), (), ((1, 1.1),), 2.1, None),
        # Published at the signal itself is too late; one minute earlier is not.
        ((-8, 0), (change(1, 2, 1, 2),), (), 1, ()),
        ((-8, 0), (change(59 / 60, 2, 1, 2),), (), 1, (2, 3, 4, 5, 6)),
    ],
)
def test_a_settlement_skipped_by_a_halt_is_no_new_interval(past, changes, halts, at, expected):
    until = W + (6 if at < 7 else 12) * HOUR
    spans = [tuple(int(W + v * HOUR) for v in span) for span in halts]
    found = expected_settlements(hours(*past), changes, int(W + at * HOUR), until, spans)
    assert found == (None if expected is None else tuple(hours(*expected)))


def test_budget_looks_behind_a_halted_gap_for_the_interval():
    history = [(t, D("0.0001")) for t in hours(0, 1, 2, 4)]
    at, until = W + 4 * HOUR + FIVE, W + 6 * HOUR
    halt = [(W + 3 * HOUR, W + 3 * HOUR + FIVE)]
    due = tuple(hours(5, 6))
    assert funding_budget(history, (), 1, D(100), at, until, halt) == (D("0.01"), due)
    assert funding_budget(history, (), 1, D(100), at, until) == (D("0.01"), due[1:])


@pytest.mark.parametrize(
    "rate,accepted_with,accepted_without",
    # D = 1.01 leaves 0.093 for funding: four settlements of 0.02325 fill it exactly.
    [("0.0002325", True, True), ("0.0002326", False, True)],
)
def test_the_skipped_settlement_decides_at_the_thirty_percent_boundary(
    rate, accepted_with, accepted_without
):
    at = W + 19 * HOUR + FIVE
    feed = Memory()
    feed.settled[A, 0] = [(W + h * HOUR, D(rate)) for h in (17, 19, 20, 21, 22, 23)]
    # Later rates never reach the budget.
    feed.settled[A, 0][2:] = [(t, D(1)) for t, _ in feed.settled[A, 0][2:]]
    notice = {"symbol": A.symbol, "launch": LAUNCH, "notice": "n"}
    halt = notice | {"start": W + 18 * HOUR, "end": W + 18 * HOUR + FIVE}
    hourly = notice | {
        "published": W,
        "effective": W + 17 * HOUR,
        "interval": HOUR,
        "first": W + 17 * HOUR,
    }
    for halts, count, accepted in (([halt], 4, accepted_with), ([], 2, accepted_without)):
        proof = evidence(TINY, halts=halts, funding_changes=[hourly])
        found = priced(signal(at), bar("100"), feed, proof)
        placed = found if isinstance(found, Order) else found.order
        assert len(placed.due) == count and isinstance(found, Order) is accepted
        assert placed.funding_unit == 100 * D(rate)


def test_settlement_at_the_forced_exit_is_counted():
    until = W + 16 * HOUR
    assert expected_settlements(hours(0, 8), (), T, until) == (until,)
    assert expected_settlements(hours(0, 8), (), T, until - 1) == ()


def test_budget_uses_the_last_rate_strictly_before_the_signal():
    history = [
        (W, D("0.0001")),
        (W + 8 * HOUR, D("0.0002")),
        (W + 16 * HOUR, D("0.05")),
    ]
    at = W + 16 * HOUR
    # At 16:00 the 16:00 rate is still unknown, so only times and the 08:00 rate count.
    late = W + DAY
    assert funding_budget(history, (), 1, D(100), at, late) == (D("0.02"), (late,))
    unit, due = funding_budget(history, (), 1, D(100), T, FLAT)
    assert unit == D("0.02") and due == (at,)
    # A rate this side would receive never lowers the budget.
    assert funding_budget(history, (), -1, D(100), T, FLAT)[0] == 0
    assert funding_budget(history[:1], (), 1, D(100), W + HOUR, FLAT) is None
    # Nothing left to settle needs no rate.
    late = [change(-9, 0, 24, 0)]
    assert funding_budget([], late, 1, D(100), W + HOUR, FLAT) == (0, ())
    assert funding_budget([], [change(-9, 0, 8, 0)], 1, D(100), W + HOUR, FLAT) is None


def test_orders_carry_the_budget_and_unproven_schedules_are_refused():
    feed = Memory()
    feed.settled[A, 0] = [(W - 8 * HOUR, D("0.001")), (W, D("0.002"))]
    found = priced(signal(low="95"), bar("100"), feed)
    assert found.funding_unit == D("0.2") and len(found.due) == 2
    assert found.cost == D("0.21") + D("0.4")
    feed.settled[A, 0] = [(W, D("0.002"))]
    assert priced(signal(low="95"), bar("100"), feed).reason == "funding_unproven"
