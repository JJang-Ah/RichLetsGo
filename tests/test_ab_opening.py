"""AB-2015 candidate B on synthetic minutes only."""

import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import ab_ledger as ledger
import ab_opening as ab

OPEN = datetime(2015, 1, 5, 14, 30, tzinfo=UTC)
FULL = ab.Session("2015-01-05", OPEN, OPEN + timedelta(minutes=390))
HALF = ab.Session("2015-11-27", OPEN, OPEN + timedelta(minutes=210))


def bar(at, o, h=None, low=None, c=None, v=1000):
    c = o if c is None else c
    return ab.Minute(
        at, D(str(o)), D(str(h or max(o, c))), D(str(low or min(o, c))), D(str(c)), D(v)
    )


def past(n=15, volume=2_000_000, opening=1000, high=101, low=99, close=100, units=1):
    return [ab.Daily(*map(D, (high, low, close, volume, opening, units)))] * n


# Average true range 2, so the stop distance is 0.2. First bar 100 -> 101, high 101.
UP = [bar(0, 100, c=100.5), bar(4, 100.5, c=101)]
DOWN = [bar(0, 100, c=99.5), bar(4, 99.5, c=99)]


def pick(side=1, level=101, distance="0.2"):
    return ab.Pick("A", side, D(level), D(distance), D(2))


def test_candidate_levels_direction_and_thresholds():
    up, down = (ab.candidate("A", past(), m, D(1)) for m in (UP, DOWN))
    assert (up.side, up.level, up.stop_distance, up.relative_volume) == (1, 101, D("0.2"), 2)
    assert (down.side, down.level) == (-1, 99)
    flat = ab.candidate("A", past(), [bar(0, 100, h=102, low=98)], D(1))
    assert flat.side == 0 and flat.relative_volume == 1  # exactly 1 qualifies
    assert ab.candidate("A", past(opening=2001), UP, D(1)) == "relative_volume"
    assert ab.candidate("A", past(volume=1_000_000), UP, D(1)).side == 1
    assert ab.candidate("A", past(volume=999_999), UP, D(1)) == "volume"
    assert ab.candidate("A", past(), [bar(0, 5, c=6)], D(1)).side == 1
    assert ab.candidate("A", past(), [bar(0, 4.99, c=6)], D(1)) == "price"
    assert ab.candidate("A", past(opening=0), UP, D(1)) == "opening_history"
    assert ab.candidate("A", past(high=100, low=100), UP, D(1)) == "zero_range"
    assert ab.candidate("A", past(), [], D(1)) == "no_opening_trade"


def test_missing_or_untraded_history_excludes_and_selection_cannot_see_later_minutes():
    assert ab.candidate("A", past(14), UP, D(1)) == "history"
    assert ab.candidate("A", [*past(7), None, *past(7)], UP, D(1)) == "history"
    with pytest.raises(ValueError, match="first five minutes"):
        ab.candidate("A", past(), [*UP, bar(5, 101)], D(1))


def test_true_range_uses_previous_close_and_split_changes_units():
    gap = [*past(14), ab.Daily(*map(D, (111, 109, 110, 2_000_000, 1000)))]
    # Thirteen ranges of 2 and one of 111 - 100 = 11.
    assert ab.candidate("A", gap, UP, D(1)).stop_distance == D(37) / 14 / 10
    before = past(high=202, low=198, close=200, volume=1_000_000, opening=500)
    assert ab.candidate("A", before, UP, D(2)) == ab.candidate("A", past(), UP, D(1))


def test_rank_keeps_twenty_and_breaks_ties_by_id():
    picks = [ab.Pick(f"{i:02}", 1, D(1), D(1), D(3 if i == 24 else 2)) for i in range(25)]
    assert [p.id for p in ab.rank(picks[::-1])] == ["24", *(f"{i:02}" for i in range(19))]


def test_long_and_short_breakouts_gap_fills_and_stops():
    # Exact touch enters at the level, a gap enters at the worse open.
    touch = ab.play(pick(), [*UP, bar(5, 100.9, h=101, low=100.9), bar(389, 103)], FULL)
    assert (touch.entry, touch.exit, touch.reason) == (101, 103, "close")
    gap = ab.play(pick(), [*UP, bar(6, 102), bar(389, 103)], FULL)
    assert gap.entry == 102
    short = ab.play(pick(-1, 99), [*DOWN, bar(6, 98), bar(389, 97)], FULL)
    assert (short.side, short.entry, short.exit) == (-1, 98, 97)
    # Later stop at the stop price, or at a worse opening gap.
    normal = ab.play(pick(), [*UP, bar(6, 101), bar(7, 101, low=100.5)], FULL)
    assert (normal.exit, normal.exit_at, normal.reason) == (D("100.8"), 7, "stop")
    assert ab.play(pick(), [*UP, bar(6, 101), bar(7, 100)], FULL).exit == 100
    covered = ab.play(pick(-1, 99), [*DOWN, bar(6, 99), bar(7, 99, h=99.2)], FULL)
    assert covered.exit == D("99.2")
    assert ab.play(pick(-1, 99), [*DOWN, bar(6, 99), bar(7, 100)], FULL).exit == 100


def test_entry_and_stop_in_the_same_minute_is_a_loss_and_there_is_no_second_entry():
    minutes = [*UP, bar(5, 100, h=105, low=99), bar(6, 106), bar(389, 120)]
    trade = ab.play(pick(), minutes, FULL)
    assert (trade.entry_at, trade.exit_at, trade.exit) == (5, 5, D("100.8"))
    short = ab.play(pick(-1, 99), [*DOWN, bar(5, 100, h=101, low=95), bar(389, 90)], FULL)
    assert short.exit == D("99.2")


def test_no_entry_in_the_first_or_last_five_minutes_including_early_close():
    for session in (FULL, HALF):
        n = session.minutes
        assert ab.play(pick(), [*UP, bar(n - 5, 102), bar(n - 1, 103)], session) is None
        entered = ab.play(pick(), [*UP, bar(n - 6, 102), bar(n - 1, 103)], session)
        assert (entered.entry_at, entered.exit_at) == (n - 6, n - 1)
    assert ab.play(pick(), UP, FULL) is None  # the first bar's own high is not a trigger
    assert ab.play(pick(0), [*UP, bar(6, 102)], FULL) is None


def test_sessions_follow_new_york_time_across_dst_and_early_close():
    winter, summer = (
        ab.Session("d", o, o + timedelta(minutes=390))
        for o in (
            datetime(2015, 3, 6, 14, 30, tzinfo=UTC),
            datetime(2015, 3, 9, 13, 30, tzinfo=UTC),
        )
    )
    assert winter.index(datetime(2015, 3, 6, 14, 30, tzinfo=UTC)) == 0
    assert summer.index(datetime(2015, 3, 9, 13, 30, tzinfo=UTC)) == 0
    assert winter.index(datetime(2015, 3, 6, 13, 30, tzinfo=UTC)) is None
    assert HALF.index(HALF.closes) is None
    assert HALF.index(HALF.closes - timedelta(minutes=1)) == 209


def test_halted_position_and_unverified_gap_hold_the_verdict():
    halted = [*UP, bar(6, 102), bar(100, 102)]
    assert ab.play(pick(), halted, FULL) == "stuck"
    day = ab.trade_day(
        FULL, {"A": past(), "B": past(3), "C": past()}, {"A": halted}, {}, frozenset({"B"})
    )
    assert day.unresolved == ("B", "A") and day.trades == ()
    assert day.excluded == {"history": 1, "no_opening_trade": 1}  # C was delisted or did not trade


def test_minutes_must_be_clean():
    for bad in (
        [bar(1, 100), bar(1, 100)],
        [bar(390, 100)],
        [bar(1, 100, h=99)],
        [bar(1, 100, v=0)],
    ):
        with pytest.raises(ValueError):
            ab.check_minutes(bad, FULL)


def test_account_uses_one_twentieth_of_previous_equity_with_two_sided_costs():
    long = ab.Trade("A", 1, 5, D(100), 389, D(110), "close")
    short = ab.Trade("B", -1, 5, D(50), 389, D(45), "close")
    outcomes = [
        ab.Outcome("2015-01-05", (long, short), {}, ()),
        ab.Outcome("2015-01-06", (long,), {}, ()),
    ]
    free = ab.account(outcomes, ledger.SCENARIOS["no_cost"])
    assert [d.equity for d in free] == [D(10_100), D("10150.5")]
    base = ab.account(outcomes, ledger.SCENARIOS["base"])
    assert base[0].traded == D(500) * (D("2.1") + D("1.9"))
    assert base[0].equity == 10_100 - base[0].traded * D("0.00205")
    assert base[0].funding == 0 and base[0].fills == 4 and base[0].exposure == 1000


def test_no_orders_after_ruin():
    loss = ab.Trade("A", -1, 5, D(1), 389, D(30), "close")
    outcomes = [ab.Outcome(f"2015-01-0{i}", (loss,), {}, ()) for i in (5, 6)]
    days = ab.account(outcomes, ledger.SCENARIOS["no_cost"])
    assert days[0].equity < 0 and days[1].equity == days[0].equity and days[1].fills == 0
    assert ledger.summarize(days)["cagr"] is None
