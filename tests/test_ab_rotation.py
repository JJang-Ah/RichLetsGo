"""AB-2015 candidate A on synthetic prices only."""

import sys
from datetime import date, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import ab_ledger as ledger
import ab_rotation as ab

FREE, BASE = ledger.SCENARIOS["no_cost"], ledger.SCENARIOS["base"]


def weekdays(first="2013-12-02", last="2015-03-31"):
    day, out = date.fromisoformat(first), []
    while day <= date.fromisoformat(last):
        if day.weekday() < 5:
            out.append(day.isoformat())
        day += timedelta(days=1)
    return out


DAYS = weekdays()


def market(final=None, days=DAYS):
    """Flat at 100 until each symbol steps to its level on 2014-12-15 (open = close)."""
    levels = {s: D(110 + i) for i, s in enumerate(ab.SYMBOLS)} | (final or {})
    return {
        s: {d: (D(100), D(100)) if d < "2014-12-15" else (levels[s], levels[s]) for d in days}
        for s in ab.SYMBOLS
    }


def run(prices, costs=FREE, last="2015-03-31"):
    return ab.simulate(prices, costs, "2015-01-01", last)


def test_selection_needs_five_strictly_positive_returns_and_breaks_ties_by_ticker():
    four = dict.fromkeys(ab.SYMBOLS, D(0)) | {s: D("0.1") for s in ("XLB", "XLE", "XLF", "XLI")}
    assert ab.select(four) == ()
    assert ab.select(four | {"XLY": D("0.1")}) == ("XLB", "XLE", "XLF")
    assert ab.select(four | {"XLY": D("0.2")}) == ("XLY", "XLB", "XLE")


def test_month_end_close_signals_and_next_session_open_trades():
    prices = market()
    found = ab.signals(prices, DAYS)
    assert list(found) == ["2015-01-01", "2015-02-02", "2015-03-02"]
    # A change on the execution session itself must not affect that session's selection.
    late = market()
    late["XLB"]["2015-02-02"] = (D(900), D(900))
    assert ab.signals(late, DAYS)["2015-02-02"] == found["2015-02-02"]
    # A change on the month-end close does.
    late["XLB"]["2015-01-30"] = (D(110), D(900))
    assert ab.signals(late, DAYS)["2015-02-02"][0] == "XLB"


def test_first_entry_scales_buys_to_pay_costs_from_cash():
    days = run(market(), BASE)
    rate = BASE.trade
    notional = ledger.CASH / (1 + rate)
    first = days[0]
    assert first.fills == 3
    assert abs(first.traded - notional) < D("1e-15")
    nights = 1  # Thursday 2015-01-01 to Friday
    funding = notional * BASE.funding_day * nights
    assert abs(first.equity - (notional - funding)) < D("1e-15")
    assert abs(first.cash + funding) < D("1e-15")  # funding makes cash slightly negative


def test_weekend_funding_counts_calendar_days_and_last_session_has_none():
    days = {d.day: d for d in run(market(), BASE)}
    friday, monday = days["2015-01-02"], days["2015-01-05"]
    assert friday.funding == friday.exposure * BASE.funding_day * 3
    assert monday.funding == monday.exposure * BASE.funding_day
    last = days["2015-03-31"]
    assert last.funding == 0 and last.exposure == 0 and last.fills == 3
    assert last.cash == last.equity


def test_rebalance_charges_only_the_difference():
    prices = market()
    held = ab.signals(prices, DAYS)["2015-01-01"]
    up, flat = held[0], held[1]
    for d in DAYS:
        if d >= "2015-01-15":
            prices[up][d] = (prices[up][d][0] * 2, prices[up][d][1] * 2)
    row = next(d for d in run(prices) if d.day == "2015-02-02")
    # Without costs: 10,000 -> 13,333.33; the doubled third sells 2,222.22, two buy 1,111.11.
    assert abs(row.equity - ledger.CASH * 4 / 3) < D("1e-15")
    assert abs(row.traded - ledger.CASH * 4 / 9) < D("1e-15")
    assert row.fills == 3 and flat in ab.signals(prices, DAYS)["2015-02-02"]


def test_below_five_positive_sells_everything_at_the_next_open_and_stays_in_cash():
    prices = market()
    for s in ab.SYMBOLS[:5]:
        for d in DAYS:
            if d == "2015-01-30":
                prices[s][d] = (prices[s][d][0], D(100))  # exactly 0% over twelve months
    by_day = {d.day: d for d in run(prices)}
    assert by_day["2015-01-30"].exposure > 0
    assert by_day["2015-02-02"].exposure == 0 and by_day["2015-02-02"].fills == 3
    assert by_day["2015-02-27"].exposure == 0
    assert by_day["2015-03-02"].fills == 3  # signal recovered at the February month end


def test_future_prices_never_change_earlier_equity():
    prices = market()
    full = run(prices, BASE)
    changed = market()
    for s in ab.SYMBOLS:
        for d in DAYS:
            if d > "2015-02-10":
                changed[s][d] = (D(7), D(7))
    cut = run(changed, BASE)
    n = DAYS.index("2015-02-10") - DAYS.index("2015-01-01") + 1
    assert [d.equity for d in full[:n]] == [d.equity for d in cut[:n]]
    assert full[n].equity != cut[n].equity


def test_ruin_liquidates_and_stops_trading():
    prices = market()
    held = ab.signals(prices, DAYS)["2015-01-01"]
    heavy = ledger.Costs(D(0), D(0), D("0.5"))  # absurd funding forces the balance below zero
    days = run(prices, heavy)
    broke = next(i for i, d in enumerate(days) if d.equity <= 0)
    assert held and all(d.exposure == 0 for d in days[broke + 1 :])
    assert sum(d.fills for d in days[broke + 2 :]) == 0
    summary = ledger.summarize(days, years=1)
    assert summary["cagr"] is None and summary["both"] is False


def test_missing_session_or_signal_history_is_an_input_error():
    prices = market()
    del prices["XLK"]["2015-02-03"]
    with pytest.raises(ValueError, match="same sessions"):
        run(prices)
    with pytest.raises(ValueError, match="12-month"):
        ab.simulate(market(days=weekdays("2014-02-03")), FREE, "2015-01-01", "2015-03-31")


def test_thresholds_include_exact_equality():
    def day(name, equity):
        return ledger.Day(name, D(equity))

    exact = ledger.CASH * D("1.15") ** 11
    good = ledger.summarize(
        [day("2015-01-02", 12500), day("2015-01-05", 10000), ledger.Day("2025-12-31", exact)]
    )
    assert good["max_drawdown"] == 0.2 and good["both"] is True
    assert good["drawdown_peak"] == "2015-01-02" and good["drawdown_trough"] == "2015-01-05"
    low = ledger.summarize([ledger.Day("2025-12-31", exact - D("1e-18"))])
    deep = ledger.summarize([day("2015-01-02", 12500), ledger.Day("2025-12-31", D("9999.99"))])
    assert low["cagr_at_least_15pct"] is False and deep["drawdown_at_most_20pct"] is False


def test_drawdown_starts_from_the_initial_capital_and_years_chain():
    s = ledger.summarize(
        [
            ledger.Day("2015-12-31", D(9000), traded=D(4000), fills=2),
            ledger.Day("2016-01-04", D(9900), traded=D(1800), fills=1),
        ]
    )
    assert s["max_drawdown"] == 0.1 and s["drawdown_peak"] == "start"
    assert s["years"]["2015"] == {"return": -0.1, "fills": 2, "round_trip_turnover": 0.2}
    assert s["years"]["2016"] == {"return": 0.1, "fills": 1, "round_trip_turnover": 0.1}
    assert s["worst_day"] == {"day": "2015-12-31", "return": -0.1}


def test_frozen_inputs_match_their_manifest_and_cover_every_session():
    prices, _ = ab.load()
    days = sorted(prices["XLB"])
    assert len(days) == 3270 and (days[0], days[-1]) == ("2013-01-02", "2025-12-31")
    assert all(sorted(p) == days for p in prices.values())
