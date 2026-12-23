"""D114 PR 2: order rules of closed stocks, exits, gate 1 and the gate 2 account."""

import json
import random
from dataclasses import replace
from decimal import localcontext
from pathlib import Path

import pytest
from d114_fixtures import evidence, stock
from d114_strategy_fixtures import (
    LAUNCH,
    TINY,
    A,
    B,
    C,
    D,
    E,
    Memory,
    W,
    bar,
    flat_bars,
    order,
    session,
    spec,
    walk,
)

from richletsgo.research.d114 import account, gate1
from richletsgo.research.d114.contracts import Contract, ContractId
from richletsgo.research.d114.gate1 import Trade, judge
from richletsgo.research.d114.model import CONTEXT, Exit, exit_at_open, exit_in_bar
from richletsgo.research.d114.rules import (
    DAY,
    FIVE,
    HOUR,
    SNAPSHOT_AT,
    STOCK,
    InputError,
    Market,
    Segment,
)
from richletsgo.research.d114.specs import (
    Reference,
    Sources,
    Tier,
    build_spec,
    inverse_power_of_ten,
    power_of_ten,
    reference_tier,
    risk_tiers,
    split_factor,
)

ROOT = Path(__file__).resolve().parents[1]
FLAT = W + DAY - FIVE
AT = W + HOUR


# --- order rules -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value,expected",
    [("0.00025", "0.001"), ("0.001", "0.001"), ("0.0010001", "0.01"), ("1", "1"), ("1.01", "10")],
)
def test_power_of_ten_is_the_smallest_one_at_or_above(value, expected):
    assert power_of_ten(D(value)) == D(expected)


@pytest.mark.parametrize(
    "price,step",
    [("2.5", "1"), ("1", "1"), ("0.99", "10"), ("10", "0.1"), ("9.99", "1"), ("3000", "0.001")],
)
def test_quantity_step_is_worth_one_to_ten_usdt(price, step):
    assert inverse_power_of_ten(D(price)) == D(step)
    assert 1 <= D(step) * D(price) < 10


EVERY = frozenset(
    {
        "tickSize",
        "qtyStep",
        "minOrderQty",
        "minNotionalValue",
        "maxMktOrderQty",
        "minLeverage",
        "maxLeverage",
        "leverageStep",
    }
)
TIERS = {"rows": [{"riskLimitValue": "1000", "maintenanceMargin": "0.02", "maxLeverage": "10"}]}
NOBODY = Reference((), None)


def closed(symbol="SYNAUSDT"):
    contract_id = ContractId(symbol, LAUNCH)
    return Contract(contract_id, contract_id.text(), W)


def test_registered_example_of_a_fully_substituted_contract():
    found = build_spec(closed(), None, TIERS, None, Sources(substitutes={A: EVERY}), NOBODY).at(
        D("2.50")
    )
    expected = {
        "tickSize": "0.001",
        "qtyStep": "1",
        "minOrderQty": "4",
        "minNotionalValue": "10",
        "maxMktOrderQty": "2000",
        "minLeverage": "1",
        "maxLeverage": "5",
        "leverageStep": "1",
    }
    assert found == {k: D(v) for k, v in expected.items()}


def test_only_missing_items_are_replaced_and_a_real_step_is_used_first():
    live = stock("SYNAUSDT", status="Closed", end=W)
    live["lotSizeFilter"] = {"qtyStep": "0.3"}
    names = frozenset({"minOrderQty", "minNotionalValue", "maxMktOrderQty"})
    built = build_spec(closed(), live, TIERS, None, Sources(substitutes={A: names}), NOBODY)
    found = built.at(D(7))
    # One step is 2.1 USDT: five steps reach 10 USDT and 2,380 steps stay under 5,000.
    assert (found["qtyStep"], found["minOrderQty"], found["maxMktOrderQty"]) == (
        D("0.3"),
        D("1.5"),
        D("714.0"),
    )
    assert found["tickSize"] == D("0.01") and built.substitutes == names
    with pytest.raises(InputError, match="may not be substituted"):
        build_spec(Contract(A, "a"), live, TIERS, None, Sources(substitutes={A: names}), NOBODY)
    unproven = build_spec(closed(), live, TIERS, None, Sources(), NOBODY)
    assert unproven.tick(D(7)) == D("0.01")
    with pytest.raises(InputError, match="unproven"):
        unproven.at(D(7))


def test_a_preserved_copy_is_converted_once_and_current_values_never_are():
    copy = stock("SYNAUSDT")
    copy["priceFilter"] = {"tickSize": "0.02"}
    copy["lotSizeFilter"] |= {"qtyStep": "0.01", "minOrderQty": "0.03", "maxMktOrderQty": "50"}
    names = frozenset({"tickSize", "qtyStep", "minOrderQty", "minNotionalValue", "maxMktOrderQty"})
    live = stock("SYNAUSDT", status="Closed", end=W) | {"priceFilter": {}, "lotSizeFilter": {}}
    sources = Sources(preserved={A: names})
    values = build_spec(closed(), live, TIERS, copy, sources, NOBODY, D(2)).values
    assert [values[n] for n in ("tickSize", "qtyStep", "minOrderQty", "maxMktOrderQty")] == [
        D("0.01"),
        D("0.02"),
        D("0.06"),
        D(100),
    ]
    assert values["minNotionalValue"] == 5 and values["maxLeverage"] == 25
    current = build_spec(closed(), copy, TIERS, copy, Sources(), NOBODY, D(2))
    assert current.values["tickSize"] == D("0.02") and current.factor == 1


def test_only_splits_after_the_copy_change_its_units():
    at = SNAPSHOT_AT
    splits = [(at - 1, 5, 1), (at, 7, 1), (at + 1, 2, 1), (at + 9, 1, 4), (at + 10, 3, 1)]
    assert split_factor(splits, at, at + 9) == D("0.5")
    raw = (ROOT / "docs/reports/D103-instruments-2026-11-10/stock.json").read_text("utf-8")
    assert json.loads(raw)["time"] == at


def table(cap="1000", margin="0.02", leverage="10"):
    return {"riskLimitValue": cap, "maintenanceMargin": margin, "maxLeverage": leverage}


def test_reference_tier_takes_the_worst_lowest_tier_of_real_tables_only():
    start = STOCK.segments[0].trade[0]
    ids = [ContractId(f"SYN{i}USDT", start - DAY) for i in range(6)]
    contracts = {i: Contract(i, i.text()) for i in ids}
    # Ended before the evaluated range, so it does not take part.
    contracts[ids[4]] = Contract(ids[4], "x", start)
    contracts[ids[5]] = Contract(ids[5], "x", start + 1)
    tables = {
        ids[0]: {"rows": [table("9000", "0.9"), table("3000", "0.01", "4")]},
        ids[1]: {"rows": [table("2000", "0.03", "50")]},
        ids[2]: {"rows": [table("1", "0.9") | {"maxLeverage": ""}]},
        ids[3]: None,
        ids[4]: {"rows": [table("1", "0.9", "1")]},
        ids[5]: {"rows": [table("5000", "0.02", "3")]},
    }
    found = reference_tier(STOCK, contracts, tables)
    assert found.contracts == (ids[0], ids[1], ids[5])
    assert found.tier == Tier(D(2000), D("0.03"), D(3))
    assert reference_tier(STOCK, contracts, dict.fromkeys(ids)).tier is None
    calm = {i: {"rows": [table()]} if i == ids[0] else None for i in ids}
    assert reference_tier(STOCK, contracts, calm).tier.leverage == 5
    needs = Sources(substitutes={A: frozenset({"risk_tiers"})})
    live = stock("SYNAUSDT", status="Closed", end=W)
    assert build_spec(closed(), live, None, None, needs, found).tiers == (found.tier,)
    with pytest.raises(InputError, match="risk_tiers"):
        build_spec(closed(), live, None, None, needs, NOBODY).at(D(100))


def test_two_tiers_with_one_limit_are_contradictory():
    with pytest.raises(InputError):
        risk_tiers([table(), table(margin="0.03")])


# --- exits -----------------------------------------------------------------------------------


@pytest.mark.parametrize("side", [1, -1])
def test_open_rules_of_a_carried_position(side):
    held = order(side=side, stop=str(100 - 2 * side))

    def at_open(move, at=AT + FIVE):
        found = exit_at_open(held, at, D(100) + side * D(move))
        return found and (found.at - AT, side * (found.price - 100), found.reason)

    assert at_open("-2") == (FIVE, -2, "stop")
    assert at_open("-3") == (FIVE, -3, "stop_gap")
    assert at_open("4") == at_open("9") == (FIVE, 4, "target")
    assert at_open("1") is None
    late = FLAT - AT
    assert at_open("1", FLAT) == (late, 1, "time")
    # A favourable gap at the forced exit still fills at the target.
    assert at_open("9", FLAT) == (late, 4, "target")
    assert at_open("-3", FLAT) == (late, -3, "stop_gap")


@pytest.mark.parametrize("side", [1, -1])
def test_inside_a_bar_the_stop_comes_first(side):
    held = order(side=side, stop=str(100 - 2 * side))

    def touched(low, high):
        ends = sorted((100 + side * D(low), 100 + side * D(high)))
        return exit_in_bar(held, AT, (D(100), ends[1], ends[0], D(100)))

    assert touched("-2", "4") == Exit(AT + FIVE - 1, D(100 - 2 * side), "stop")
    assert touched("-1.99", "4") == Exit(AT + FIVE - 1, D(100 + 4 * side), "target")
    assert touched("-1.99", "3.99") is None


# --- gate 1 ----------------------------------------------------------------------------------


def feed_with(**prices):
    """Whole flat day for each contract, with the given bars replaced: name -> {time: bar}."""
    feed = Memory()
    for name, changed in prices.items():
        rows = flat_bars(W, W + DAY) | changed
        feed.prices[ContractId(f"SYN{name}USDT", LAUNCH)] = {
            t: b for t, b in rows.items() if b is not None
        }
    return feed


def halted(*spans, name="A"):
    """Evidence of announced halts, each [start, end)."""
    rows = [
        {"symbol": f"SYN{name}USDT", "launch": LAUNCH, "notice": "n", "start": a, "end": b}
        for a, b in spans
    ]
    return evidence(TINY, halts=rows)


def follow(orders, feed, proof=None):
    return gate1.follow(orders, feed, proof or halted())


def test_unit_result_counts_price_costs_and_funding_once():
    feed = feed_with(A={AT + HOUR: bar(100, high=104)})
    feed.settled[A, 0] = [
        (AT, D(1)),  # at the entry: not ours
        (AT + HOUR, D("0.001")),  # at the open of the exit bar: ours
        (AT + HOUR + FIVE, D(1)),  # at the end of the exit bar: already out
    ]
    feed.marks[A, AT + HOUR] = D(200)
    (trade,) = follow([order()], feed).trades
    assert (trade.exit.price, trade.exit.at) == (104, AT + HOUR + FIVE - 1)
    assert trade.funding == D("0.2") and trade.gross_r == 2
    # Fee 0.055% and slippage 0.05% on both fills, then funding, all over D = 2.
    assert trade.cost_r == (204 * D("0.00105") + D("0.2")) / 2
    parts = gate1.costs(trade)
    assert sum(parts.values()) - 2 * parts["funding_received"] == trade.cost_r * 2
    short = follow([order(side=-1, stop="102")], feed).trades[0]
    assert short.exit.reason == "stop" and short.funding == D("-0.2")


def test_a_setup_formed_while_holding_is_not_used():
    stop_open = AT + HOUR
    feed = feed_with(A={stop_open: bar(97)})
    first = order()
    # The gap exit happens at the open of 02:00, so a setup ending 02:00 still counts as held.
    same = order(at=stop_open + FIVE, setup=stop_open)
    later = order(at=stop_open + 4 * FIVE, setup=stop_open + 3 * FIVE)
    found = follow([first, same, later], feed)
    assert [t.order for t in found.trades] == [first, later] and found.held == 1
    # Stopped inside the bar before: free again at the next boundary.
    feed = feed_with(A={stop_open - FIVE: bar(100, low=97)})
    assert follow([first, same], feed).held == 0
    # An entry at the setup time itself also counts as holding.
    twin = order(at=AT + FIVE, setup=AT)
    assert follow([first, twin], feed_with(A={})).held == 1


def test_a_halt_is_waited_out_but_a_missing_forced_exit_stays_open():
    gone = {AT + i * FIVE: None for i in range(1, 6)}
    feed = feed_with(A=gone | {AT + 6 * FIVE: bar(96)})
    (trade,) = follow([order()], feed).trades
    assert (trade.exit.at, trade.exit.price, trade.exit.reason) == (AT + 6 * FIVE, 96, "stop_gap")
    result = follow([order()], feed_with(A={FLAT: None}))
    assert result.trades == [] and len(result.unresolved) == 1
    assert judge([], 1)["verdict"] == "UNDECIDED"


def test_a_contract_that_ends_while_held_leaves_the_market_undecided():
    gone = {t: None for t in range(AT + HOUR, W + DAY, FIVE)}
    result = follow([order()], feed_with(A=gone))
    assert result.trades == [] and len(result.unresolved) == 1
    # Three hundred good trades elsewhere cannot outvote one open position.
    found = judge(trades(["0.5"] * 300), len(result.unresolved))
    assert found["verdict"] == "UNDECIDED" and "no price" in found["reason"]
    with pytest.raises(account.Unresolved):
        simulate([order()], feed_with(A=gone))


def trades(values, *, days=1, contract=A):
    """Trades whose net R is exactly each value (no cost: rate and funding cancel out)."""
    made = []
    for i, value in enumerate(values):
        at = W + (i % days) * DAY + HOUR + (i // days % 250) * FIVE
        entry = order(contract, at, slippage="-0.00055", rank=i % 7 + 1)
        made.append(Trade(entry, Exit(at + FIVE, 100 + 2 * D(value), "time"), ()))
    return made


@pytest.mark.parametrize(
    "count,verdict,removed",
    [(0, "UNDECIDED", 0), (299, "UNDECIDED", 3), (300, "PASS", 3), (301, "PASS", 4)],
)
def test_three_hundred_trades_are_needed(count, verdict, removed):
    found = judge(trades(["0.5"] * count))
    assert (found["verdict"], found["removed_top"], found["trades"]) == (verdict, removed, count)
    assert found["mean_net_r"] == (D("0.5") if count else None)


def test_each_average_must_be_above_zero_before_rounding():
    zero = judge(trades([0] * 300))
    assert zero["verdict"] == "FAIL" and zero["mean_net_r"] == 0
    with localcontext(CONTEXT):
        tiny = judge(trades(["1e-30"] * 300))
    assert tiny["verdict"] == "PASS"
    # A few large winners carry the plain average only.
    lucky = judge(trades([200, 200, 200, *["-0.5"] * 297]))
    assert lucky["conditions"] == {
        "mean_net_r": True,
        "mean_net_r_without_top": False,
        "mean_net_r_by_entry_day": True,
        "enough_trades": True,
    }
    assert lucky["verdict"] == "FAIL"
    # One crowded good day against many small bad days.
    good, bad = trades([1] * 250), trades([-1] * 50, days=50)
    moved = [Trade(order(A, t.order.signal.at + DAY, slippage="-0.00055"), t.exit, ()) for t in bad]
    crowded = judge(good + moved)
    assert crowded["conditions"]["mean_net_r"] and crowded["conditions"]["mean_net_r_without_top"]
    assert crowded["conditions"]["mean_net_r_by_entry_day"] is False
    assert crowded["entry_days"] == 51 and crowded["verdict"] == "FAIL"


def test_equal_winners_leave_by_time_then_symbol():
    # 101 trades, two removed among four equal best ones: the earliest, then symbol A.
    base = trades(["0.1"] * 97)
    late = AT + 20 * HOUR

    def best(contract, at):
        return Trade(order(contract, at, slippage="-0.00055"), Exit(at + FIVE, D(110), "time"), ())

    tied = [best(B, late), best(A, late), best(C, late), best(C, late - HOUR)]
    marked = {id(t): i for i, t in enumerate(tied)}
    seen = sorted(tied, key=lambda t: (-t.net_r, t.order.signal.at, t.order.signal.contract))
    assert [marked[id(t)] for t in seen] == [3, 1, 0, 2]
    found = judge(base + tied)
    assert found["removed_top"] == 2
    assert found["mean_net_r_without_top"] == CONTEXT.divide(D("19.7"), D(99))


def test_first_five_entries_a_day_are_only_reported():
    rows = [
        Trade(order(c, at, slippage="-0.00055", rank=r), Exit(at + FIVE, D(price), "time"), ())
        for c, at, r, price in [
            (A, AT, 2, 102),
            (B, AT, 1, 104),
            (C, AT + FIVE, 1, 100),
            (A, AT + HOUR, 1, 100),
            (B, AT + HOUR, 3, 100),
            (E, AT + HOUR, 3, 200),
            (A, AT + DAY, 1, 98),
        ]
    ]
    found = judge(rows[::-1])["first_five_a_day"]
    # B, A and C, then A and B; E is the sixth entry of that day. The next day counts anew.
    assert found == {"trades": 6, "mean_net_r": CONTEXT.divide(D(2), D(6))}


# --- gate 2 ----------------------------------------------------------------------------------


def simulate(orders, feed, market=TINY, specs=None, days=None, proof=None):
    calendars = days or [
        [session(i) for i in range((s.trade[1] - s.trade[0]) // DAY)] for s in market.segments
    ]
    ids = {o.signal.contract for o in orders}
    rules = {i: spec() for i in ids} | (specs or {})
    return account.simulate(market, lambda i: calendars[i], orders, rules, feed, proof or halted())


def test_registered_size_and_leverage_example():
    # E = 10,000, d = 1.1%, round trip 0.31%: 30 / 1.41 per 100 USDT, margin fits at 3x only.
    entry = order(stop="98.9", slippage="0.001")
    result = simulate([entry], feed_with(A={}))
    (done,) = result.closed
    position = done.position
    assert entry.cost == D("0.31") and position.quantity == D("21.276")
    assert position.quantity * 100 == D("2127.6") and position.leverage == 3
    assert position.margin < 1000 and position.quantity * 50 > 1000
    # Flat prices: the time exit at 23:55 loses only the round-trip cost.
    assert (done.exit.at, done.exit.reason) == (FLAT, "time")
    assert result.end == 10_000 - position.quantity * D("0.31")
    assert done.net == result.end - 10_000 == -(done.fee + done.slippage)
    assert result.days[0].entries == 1 and len(result.days) == 7


@pytest.mark.parametrize(
    "margin,expected",
    [("0.01", 1), ("0.9", "liquidation_distance")],
)
def test_the_lowest_leverage_that_fits_is_used(margin, expected):
    entry = order(stop="90")  # 30 / 10.21 -> 293.8 USDT: one times already fits the budget
    rules = spec((("1000000", margin, "25"),))
    result = simulate([entry], feed_with(A={}), specs={A: rules})
    if isinstance(expected, int):
        assert result.closed[0].position.leverage == expected
    else:
        assert [r.reason for r in result.refused] == [expected]


def test_leverage_five_and_its_absence_with_forced_boundary_inputs():
    """The cost filter keeps real orders below five times; a free, tight order reaches it."""
    tight = order(stop="99.35", slippage="-0.00055")
    quantity = D("46.153")  # 30 / 0.65
    result = simulate([tight], feed_with(A={}))
    assert (result.closed[0].position.quantity, result.closed[0].position.leverage) == (quantity, 5)
    capped = spec((("1000000", "0.01", "4"),))
    refused = simulate([tight], feed_with(A={}), specs={A: capped}).refused
    assert [r.reason for r in refused] == ["margin_budget"]
    coarse = spec(minLeverage="1", leverageStep="3")  # allows 1 and 4 only
    refused = simulate([tight], feed_with(A={}), specs={A: coarse}).refused
    assert [r.reason for r in refused] == ["margin_budget"]


def test_liquidation_distance_accepts_equality():
    # One times, m = 0.6: Q = 60 and half of the distance is 20.
    rules = spec((("1000000", "0.6", "1"),))
    for stop, count in (("80", 1), ("79.99", 0)):
        result = simulate([order(stop=stop)], feed_with(A={}), specs={A: rules})
        assert len(result.closed) == count
        assert [r.reason for r in result.refused] == ["liquidation_distance"][count:]
    assert simulate([order(stop="80")], feed_with(A={}), specs={A: rules}).closed[
        0
    ].position.liquidation == D(60)


def test_risk_tier_limits_include_their_own_boundary():
    entry = order(stop="90")
    quantity = simulate([entry], feed_with(A={})).closed[0].position.quantity
    edge = str(quantity * 100)
    for cap, margin in ((edge, "0.01"), (str(quantity * 100 - D("0.01")), "0.02")):
        rules = spec(((cap, "0.01", "25"), ("9999", "0.02", "25")))
        done = simulate([entry], feed_with(A={}), specs={A: rules}).closed[0]
        assert done.position.tier == D(margin)
    small = spec((("100", "0.01", "25"),))
    refused = simulate([entry], feed_with(A={}), specs={A: small}).refused
    assert [r.reason for r in refused] == ["risk_tier"]


@pytest.mark.parametrize(
    "values,reason",
    [
        ({"minOrderQty": "3"}, "below_minimum"),
        ({"minNotionalValue": "294"}, "below_minimum"),
        ({"qtyStep": "3"}, "below_minimum"),
        ({"maxMktOrderQty": "2.9"}, "above_maximum"),
        ({"minOrderQty": "2.938", "maxMktOrderQty": "2.938"}, None),
    ],
)
def test_quantity_limits_refuse_instead_of_resizing(values, reason):
    result = simulate([order(stop="90")], feed_with(A={}), specs={A: spec(**values)})
    assert [r.reason for r in result.refused] == ([reason] if reason else [])
    if not reason:
        assert result.closed[0].position.quantity == D("2.938")


def many(count, *, start=AT, gap=HOUR, **values):
    return [order(A, start + i * gap, **values) for i in range(count)]


def test_five_entries_a_day_then_none_and_nothing_carries_over():
    wins = {
        AT + i * HOUR + FIVE: bar(100, high=104) for i in range(6)
    }  # each target is reached five minutes later
    feed = feed_with(A=wins)
    feed.prices[A] |= {t + DAY: b for t, b in feed.prices[A].items()}
    orders = many(6) + many(6, start=AT + DAY)
    result = simulate(orders, feed)
    assert [d.entries for d in result.days] == [5, 5, 0, 0, 0, 0, 0]
    assert account.refusal_counts(result) == {"daily_entries": 2}
    assert all(c.net > 0 for c in result.closed)


def test_three_losses_in_a_row_stop_the_day_and_a_flat_result_resets():
    falls = {AT + i * HOUR + FIVE: bar(100, low=98) for i in range(5)}
    result = simulate(many(5), feed_with(A=falls))
    assert result.days[0].entries == 3 and result.days[0].stopped == "streak"
    assert account.refusal_counts(result) == {"day_streak": 2}
    assert result.longest_streak == 3
    # The published longest run crosses midnight although the daily count starts over.
    feed = feed_with(A=falls)
    feed.prices[A] |= {t + DAY: b for t, b in feed.prices[A].items()}
    result = simulate(many(3) + many(2, start=AT + DAY), feed)
    assert result.longest_streak == 5 and result.days[1].entries == 2
    # A win in between resets the count, so the fifth entry is still allowed.
    falls[AT + 2 * HOUR + FIVE] = bar(100, high=104)
    result = simulate(many(5), feed_with(A=falls))
    assert result.days[0].entries == 5 and result.longest_streak == 2


def test_day_loss_limit_counts_open_losses_and_blocks_only_that_day():
    # A gap to 60 costs far more than the plan: over 1.5% of the day's start.
    crash = {AT + HOUR: bar(60)}
    feed = feed_with(A=crash, B={})
    feed.prices[B] |= flat_bars(W + DAY, W + 2 * DAY)
    orders = [order(), order(B, AT + 2 * HOUR), order(B, AT + DAY)]
    result = simulate(orders, feed)
    assert result.days[0].stopped == "loss" and result.days[1].entries == 1
    assert [(r.reason, r.order.signal.at) for r in result.refused] == [("day_loss", AT + 2 * HOUR)]
    assert result.days[1].start == result.days[0].end


def test_at_most_three_positions_and_rank_then_id_order():
    orders = [order(c, rank=r) for c, r in ((E, 2), (A, 2), (C, 3), (B, 1))]
    feed = feed_with(A={}, B={}, C={}, E={})
    result = simulate(orders, feed)
    assert [c.position.order.signal.contract for c in result.closed] == [A, B, E]
    assert [(r.reason, r.order.signal.contract) for r in result.refused] == [("positions", C)]
    assert result.most_positions == 3


def test_added_risk_of_open_positions_shrinks_the_next_order():
    """0.015B minus the loss so far and the remaining risk of what is held."""
    held = [order(c, stop="98", unit="0.1", due=(W + 8 * HOUR, W + 16 * HOUR)) for c in (A, B)]
    late = order(C, W + 9 * HOUR, stop="98")
    feed = feed_with(A={}, B={}, C={})
    # Both fall to 98.5 without touching the stop: the loss uses up most of the day.
    for contract in (A, B):
        feed.prices[contract] |= {t: bar("98.5") for t in range(W + 9 * HOUR, W + DAY, FIVE)}
    with localcontext(CONTEXT):
        book = account.Account(W)
        book.new_day(W, True)
        for entry in held:
            account.enter(book, entry, spec(), feed)
        first = book.positions[A]
        assert first.quantity == account.down(D(30) / D("2.41"), D("0.001"))
        for position in book.positions.values():
            position.last = D("98.5")
        book.cash -= 80  # earlier losses of the same day, still below the daily stop
        at = W + 9 * HOUR
        value = book.equity()
        risk = sum(
            p.quantity * (D("0.5") + 98 * D("0.00105") + D("0.1")) for p in book.positions.values()
        )
        assert sum(p.added_risk(at) for p in book.positions.values()) == risk
        budget = 150 - (10_000 - value) - risk
        assert 0 < budget < D("0.003") * value
        account.enter(book, late, spec(), feed)
        expected = account.down(budget / (late.distance + late.cost), D("0.001"))
        assert book.positions[C].quantity == expected


def test_notional_limits_use_equity_and_current_prices():
    free = {"slippage": "-0.00055"}
    near = order(stop="99.4", **free)  # 30 / 0.6 -> 5,000 USDT, exactly 0.5E
    rules = {c: spec((("1000000", "0.01", "25"),)) for c in (A, B, C, E)}
    with localcontext(CONTEXT):
        book = account.Account(W)
        book.new_day(W, True)
        one = account.choose(near, rules[A].at(D(100)), rules[A], book, book.equity())
        assert one[0] == 50 and one[2] == 5
        beyond = order(stop="99.41", **free)
        two = account.choose(beyond, rules[A].at(D(100)), rules[A], book, book.equity())
        assert two == "contract_limit"
        # 10,000 USDT are held next to their stops, so only the 1.5E ceiling is left to bind.
        for contract in (A, B):
            account.enter(book, order(contract, stop="90", **free), rules[contract], Memory())
            book.positions[contract] = replace(
                book.positions[contract],
                order=order(contract, stop="99.99", **free),
                quantity=D(50),
                margin=D(0),
                last=D(100),
            )
        rule = rules[C].at(D(100))
        found = account.choose(near, rule, rules[C], book, D(10_000))
        assert found[0] * 100 == 5000  # exactly 1.5E in total
        book.positions[B].quantity = D("50.001")
        assert account.choose(near, rule, rules[C], book, D(10_000)) == "total_limit"


def test_same_time_order_is_funding_then_exit_then_entry():
    at = W + 8 * HOUR
    feed = feed_with(A={at: bar(98)}, B={})
    feed.settled[A, 0] = [(W, D(0)), (at, D("0.01")), (W + 16 * HOUR, D(1))]
    feed.settled[B, 0] = [(at, D(1))]
    orders = [order(A, stop="98", target="110"), order(B, at)]
    result = simulate(orders, feed)
    first, second = result.closed
    quantity = first.position.quantity
    # The settlement at the exit open is paid, the one at another entry is not.
    assert first.funding == quantity and (first.exit.at, first.exit.reason) == (at, "stop")
    assert second.funding == 0
    # B is sized after A's payment and exit.
    after = 10_000 + first.net
    expected = account.down(D("0.003") * after / D("2.21"), D("0.001"))
    assert second.position.quantity == expected


@pytest.mark.parametrize("side", [1, -1])
@pytest.mark.parametrize("beyond", ["0", "3"])
def test_open_at_or_beyond_q_liquidates_and_ends_the_account(side, beyond):
    at = AT + HOUR
    held = order(side=side, stop=str(100 - 2 * side))
    probe = simulate([held], feed_with(A={})).closed[0].position
    price = probe.liquidation - side * D(beyond)
    feed = feed_with(A={at: bar(price)}, B={at: bar(101)})
    later = order(C, at + HOUR)
    result = simulate([held, order(B), later], feed)
    hit, other = result.closed
    assert (hit.exit.price, hit.exit.reason) == (price, "liquidation")
    assert (other.exit.price, other.exit.reason, other.exit.at) == (101, "account_ended", at)
    assert result.ended == {"kind": "liquidation", "at": at}
    assert len(result.liquidations) == 1 and result.overlaps == []
    assert len(result.closed) == 2 and len(result.days) == 7
    assert result.days[-1].end == result.end
    verdict = account.judge(TINY, result)
    assert verdict["verdict"] == "FAIL" and not verdict["conditions"]["no_liquidation_or_ruin"]


@pytest.mark.parametrize("side", [1, -1])
def test_stop_q_and_target_inside_one_bar_is_one_stop(side):
    at = AT + HOUR
    held = order(side=side, stop=str(100 - 2 * side))
    q = simulate([held], feed_with(A={})).closed[0].position.liquidation
    ends = sorted((q, D(100 + 10 * side)))
    for wide, count in ((bar(100, ends[1], ends[0], 100), 1), (bar(100, 105, 95, 100), 0)):
        result = simulate([held], feed_with(A={at: wide}))
        (done,) = result.closed
        assert (done.exit.reason, done.exit.price) == ("stop", held.stop)
        assert result.liquidations == [] and len(result.overlaps) == count
        assert result.ended is None


def test_a_gap_just_inside_q_is_a_stop_and_the_forced_exit_ignores_the_bar():
    held = order()
    q = simulate([held], feed_with(A={})).closed[0].position.liquidation
    result = simulate([held], feed_with(A={AT + HOUR: bar(q + D("0.01"), low=1)}))
    assert result.closed[0].exit.reason == "stop_gap" and result.overlaps == []
    result = simulate([held], feed_with(A={FLAT: bar(100, high=500, low=1)}))
    assert result.closed[0].exit == Exit(FLAT, D(100), "time") and result.overlaps == []


def test_other_positions_without_a_price_leave_the_account_undecided():
    at = AT + HOUR
    held = [order(), order(B)]
    with pytest.raises(account.Unresolved, match="SYNBUSDT"):
        simulate(held, feed_with(A={at: bar(1)}, B={at: None}))
    with pytest.raises(account.Unresolved, match="forced exit"):
        simulate([order()], feed_with(A={FLAT: None}))
    # Halted for a while only: valued at the last price, then the gap rule applies.
    gap = {at + i * FIVE: None for i in range(4)}
    result = simulate([order()], feed_with(A=gap | {at + 4 * FIVE: bar(97)}))
    assert result.closed[0].exit == Exit(at + 4 * FIVE, D(97), "stop_gap")


@pytest.mark.parametrize("side", [1, -1])
def test_bars_served_during_a_halt_neither_fill_nor_value_in_either_gate(side):
    """The raw bar stays readable, but only the first open after the halt can close."""
    start, end = AT + HOUR, AT + 2 * HOUR
    entry = order(side=side, stop=str(100 - 2 * side))
    wild = {t: bar(100 - 50 * side, high=500, low=1) for t in range(start, end, FIVE)}
    proof = halted((start, end))
    for resumed, reason in ((97, "stop_gap"), (100, None), (105, "target")):
        price = D(100) + side * (resumed - 100)
        feed = feed_with(A=wild | {end: bar(price)})
        absent = feed_with(A=dict.fromkeys(wild) | {end: bar(price)})
        assert feed.bars(A, start, end) == wild
        unit = follow([entry], feed, proof)
        book = simulate([entry], feed, proof=proof)
        assert unit == follow([entry], absent) and book == simulate([entry], absent)
        (trade,), (done,) = unit.trades, book.closed
        if reason:
            fill = price if reason == "stop_gap" else entry.target
            assert trade.exit == done.exit == Exit(end, fill, reason)
        else:
            assert trade.exit == done.exit == Exit(FLAT, D(100), "time")
        assert book.ended is None and book.overlaps == [] and book.drawdown < D("0.01")
    # Without the announcement the same bars count.
    assert follow([entry], feed).trades[0].exit.at == start


@pytest.mark.parametrize("span", [(FLAT, FLAT + FIVE), (FLAT + 60_000, FLAT + 120_000)])
def test_a_forced_exit_inside_a_halt_is_impossible_although_a_bar_is_served(span):
    proof, feed = halted(span), feed_with(A={})
    unit = follow([order()], feed, proof)
    assert unit.trades == [] and len(unit.unresolved) == 1
    with pytest.raises(account.Unresolved, match="forced exit"):
        simulate([order()], feed, proof=proof)
    # A halt that ends exactly at the forced exit leaves its open usable.
    early = halted((FLAT - FIVE, FLAT))
    assert follow([order()], feed, early).trades[0].exit.at == FLAT
    assert simulate([order()], feed, proof=early).closed[0].exit.at == FLAT


def test_no_position_is_closed_at_a_halted_bar_when_the_account_ends():
    at = AT + HOUR
    with pytest.raises(account.Unresolved, match="SYNBUSDT"):
        simulate(
            [order(), order(B)],
            feed_with(A={at: bar(1)}, B={}),
            proof=halted((at, at + FIVE), name="B"),
        )


def synthetic_account(value, *, start=None, peak=None):
    book = account.Account(W)
    book.cash = D(value)
    book.new_day(W, True)
    if start is not None:
        book.day.start = D(start)
    if peak is not None:
        book.peak = D(peak)
    return book


def test_exactly_twenty_percent_stops_for_good_but_still_meets_the_limit():
    with localcontext(CONTEXT):
        book = synthetic_account(8000, peak=10_000)
        book.update(AT)
        assert book.stop_at == AT and book.within and book.drawdown == D("0.2")
        account.enter(book, order(), spec(), Memory())
        assert [r.reason for r in book.refused] == ["permanent_stop"]
        # A new day clears the daily stop, never the permanent one.
        book.new_day(W + DAY, True)
        account.enter(book, order(at=AT + DAY), spec(), Memory())
        assert len(book.refused) == 2 and not book.positions
        lower = synthetic_account("7999.99", peak=10_000)
        lower.update(AT)
        assert not lower.within


def test_daily_loss_stop_includes_its_boundary():
    with localcontext(CONTEXT):
        for value, stopped in (("9850", "loss"), ("9850.01", None)):
            book = synthetic_account(value, start=10_000)
            book.update(AT)
            assert book.day.stopped == stopped
            # Recovering later the same day does not lift it; the next day does.
            book.cash = D(10_000)
            book.update(AT + FIVE)
            assert book.day.stopped == stopped
            book.new_day(W + DAY, True)
            assert book.day.stopped is None


def test_reserved_margin_and_unpaid_costs_leave_less_for_the_next_order():
    with localcontext(CONTEXT):
        entry, rules = order(B, stop="90"), spec()
        book = synthetic_account(10_000)
        quantity, margin, *_ = account.choose(entry, rules.at(D(100)), rules, book, book.equity())
        needed = margin + quantity * entry.cost
        account.enter(book, order(unit="0.01", due=(FLAT,)), rules, Memory())
        held = book.positions[A]
        value = book.equity()
        quantity, margin, *_ = account.choose(entry, rules.at(D(100)), rules, book, value)
        needed = margin + quantity * entry.cost
        unpaid = held.quantity * (98 * D("0.00105") + D("0.01"))
        for extra, fits in ((0, True), (D("0.01"), False)):
            held.margin = value - unpaid - needed + extra
            found = account.choose(entry, rules.at(D(100)), rules, book, value)
            # A higher leverage needs less margin, so only one times decides at the edge.
            assert (found[2] == 1) is fits
        held.margin = value
        assert account.choose(entry, rules.at(D(100)), rules, book, value) == "balance"


def test_first_and_deepest_times_are_kept():
    with localcontext(CONTEXT):
        book = synthetic_account(10_000)
        for at, value in enumerate((11_000, 10_450, 11_000, 10_450, 11_000)):
            book.cash = D(value)
            book.update(at)
        assert (book.drawdown, book.peak_at, book.trough_at) == (D("0.05"), 0, 1)


def test_ruin_ends_everything_at_the_observed_prices():
    at = AT + HOUR
    feed = feed_with(A={}, B={})
    feed.settled[A, 0] = [(at, D(1))]
    feed.marks[A, at] = D(100_000)
    result = simulate([order(), order(B), order(B, at + HOUR)], feed)
    assert result.ended == {"kind": "ruin", "at": at} and result.end < 0
    assert {c.exit.reason for c in result.closed} == {"ruin"}
    verdict = account.judge(TINY, result)
    assert verdict["annual_return"] is None and verdict["verdict"] == "FAIL"
    assert [d.end for d in result.days] == [result.end] * 7


def test_goal_records_slots_and_separates_only_later_entries():
    with localcontext(CONTEXT):
        for entries, left in ((3, 2), (5, 0), (2, 3)):
            book = synthetic_account(10_100, start=10_000)
            book.day.entries = entries
            book.update(AT)
            assert (book.day.goal_at, book.day.slots_left) == (AT, left)
            book.cash = D(10_300)
            book.update(AT + FIVE)
            assert book.day.goal_at == AT and book.day.goal_equity == 10_100
        book = synthetic_account("10099.99", start=10_000)
        book.update(AT)
        assert book.day.goal_at is None
        # The entry that led there is not "later"; the next one is, even at the same time.
        book = synthetic_account(10_000)
        account.enter(book, order(), spec(), Memory())
        # Up 7.6: over +1%, while the open risk still leaves room for one more order.
        book.positions[A].last = D("107.6")
        book.update(AT + FIVE)
        account.enter(book, order(B, AT + FIVE), spec(), Memory())
        assert not book.positions[A].after_goal and book.positions[B].after_goal
        # Reaching the goal is no reason to stop.
        assert book.day.stopped is None


def test_stock_windows_carry_cash_peak_and_stop_but_not_days():
    start, second = W, W + 30 * DAY
    market = Market(
        "stock",
        tuple(Segment((a, a + 2 * DAY), (a, a + 2 * DAY)) for a in (start, second)),
        20,
    )
    days = [[session(0), session(1)], [session(30), session(31)]]
    feed = feed_with(A={AT + FIVE: bar(100, high=104)})
    feed.prices[A] |= {t + 30 * DAY: b for t, b in feed.prices[A].items()}
    orders = [order(), order(at=AT + 30 * DAY, segment=1)]
    feed.settled[A, 1] = []
    result = simulate(orders, feed, market, days=days)
    assert [d.day for d in result.days] == [W, W + DAY, second, second + DAY]
    assert result.days[2].start == result.days[1].end == 10_000 + result.closed[0].net
    assert result.closed[1].position.quantity > result.closed[0].position.quantity


def ended_with(end, *, within=True):
    return account.Result(
        [], [], [], 0, [], [], D(end), None, None, D("0.2"), within, None, None, {}, 0, 0
    )


def test_annual_return_is_compared_without_rounding():
    with localcontext(CONTEXT):
        exact = 10_000 * D("1.15") ** (D(57) / 12)
    above, below = exact + D("1e-20"), exact - D("1e-20")
    assert account.judge(TINY, ended_with(above))["verdict"] == "PASS"
    assert account.judge(TINY, ended_with(below))["verdict"] == "FAIL"
    assert account.judge(TINY, ended_with(above, within=False))["verdict"] == "FAIL"
    found = account.judge(STOCK, ended_with(D(10_500)))
    assert found["years"] == [107, 365]
    assert float(found["annual_return"]) == pytest.approx(1.05 ** (365 / 107) - 1)


@pytest.mark.parametrize("seed", range(6))
def test_random_accounts_keep_every_limit_and_balance_to_the_cent(seed):
    """Whatever the prices do, the book must balance and no limit may be crossed."""
    source = random.Random(seed)
    feed = Memory()
    ids = (A, B, C, E)
    for i, contract in enumerate(ids):
        feed.prices[contract] = walk(seed * 10 + i, W, W + 7 * DAY, move=0.006)
        feed.settled[contract, 0] = [
            (t, D(source.randrange(-20, 21)) / 10_000) for t in range(W, W + 7 * DAY, 8 * HOUR)
        ]
        for t, _ in feed.settled[contract, 0]:
            feed.marks[contract, t] = feed.prices[contract][t][0]
    orders = []
    for _ in range(150):
        contract, side = source.choice(ids), source.choice((1, -1))
        at = W + source.randrange(7) * DAY + source.randrange(1, 287) * FIVE
        price = feed.prices[contract][at][0]
        stop = price * (1 - side * D(source.randrange(8, 40)) / 1000)
        orders.append(
            order(contract, at, side=side, price=price, stop=stop, rank=ids.index(contract) + 1)
        )
    unique = {(o.signal.contract, o.signal.at): o for o in orders}
    orders = sorted(unique.values(), key=lambda o: o.signal.at)
    result = simulate(orders, feed)
    assert len(result.closed) > 10
    assert len(result.closed) + len(result.refused) + result.held == len(orders)
    assert abs(10_000 + sum(c.net for c in result.closed) - result.end) < D("1e-30")
    assert sum(d.entries for d in result.days) == len(result.closed)
    assert max(d.entries for d in result.days) <= 5 and result.most_positions <= 3
    for day in result.days:
        todays = [c for c in result.closed if c.position.order.signal.at // DAY * DAY == day.day]
        assert abs(day.start + sum(c.net for c in todays) - day.end) < D("1e-30")
        assert day.end <= day.start * 2
    for done in result.closed:
        position = done.position
        entry = position.order
        risk = position.quantity * (entry.distance + entry.cost)
        assert risk <= D("0.003") * max(d.start for d in result.days)
        assert position.margin * position.leverage == pytest.approx(position.quantity * entry.price)
        assert entry.signal.at <= done.exit.at <= entry.signal.session.flat
    # The same prices, followed one unit at a time, exit at the same places.
    for done in result.closed:
        alone = follow([done.position.order], feed).trades[0]
        assert alone.exit == done.exit
        assert abs(alone.funding * done.position.quantity - done.funding) < D("1e-30")
