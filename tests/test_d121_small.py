"""Order limits, attribution and closing of the small D121 account, on generated prices only."""

import json
import sys
from decimal import Decimal as D
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
try:
    import d121_rules as rules
    import d121_small as small
    import d121_small_replay as study
finally:
    sys.path.pop(0)

X = "XUSDT"
SPEC = small.Spec(D("0.1"), D("0.1"), D(5), D(1000))


class Fake:
    """Flat hours: every bar opens and closes at that hour's price."""

    def __init__(self, prices, rates=(), gone=()):
        self.prices, self.rates, self.gone = prices, dict(rates), set(gone)

    def bar(self, symbol, hour):
        row = self.prices[symbol]
        return (float(row[hour]),) * 4 if hour < len(row) else None

    def funding(self, symbol, hour):
        return self.rates.get((symbol, hour))

    def daily_turnover(self, symbol, hour):
        return 3e8

    def delisted(self, symbol, hour):
        return symbol in self.gone


def setup(prices=(10, 10, 10), r="0", d="0", **more):
    """An account at hour 0 that already holds r and d of X, with a matching exchange."""
    account, exchange = small.SmallAccount.start(D(250), 0), small.Exchange({X: SPEC})
    for name, quantity in (("R", D(r)), ("D", D(d))):
        if quantity:
            account.books[name].quantity[X] = quantity
    exchange.move(X, D(r) + D(d))
    return Fake({X: prices}, **more), account, exchange


def weight(quantity, price=10, equity=125):
    return {X: (abs(quantity) + 0.05) * price / equity * (1 if quantity >= 0 else -1)}


def held(account):
    return tuple(account.books[s].quantity.get(X, D(0)) for s in small.STRATEGIES)


# --- limits ---------------------------------------------------------------------------------


@pytest.mark.parametrize("sign", [1, -1])
def test_quantities_are_cut_toward_zero_and_never_raised(sign):
    market, account, exchange = setup()
    account.trade(market, exchange, {"R": {X: sign * 0.0799}, "D": {}})
    assert held(account)[0] == sign * D("0.9")  # 0.99875 wanted
    assert SPEC.down(D("0.0999")) == 0
    coarse = small.Spec(D("0.1"), D("0.5"), D(5), D(1000))
    assert coarse.down(D("0.49")) == 0 and coarse.down(D("0.59")) == D("0.5")


def test_minimum_value_is_checked_after_cutting():
    market, account, exchange = setup()
    [skip] = account.trade(market, exchange, {"R": {X: 4.99 / 125}, "D": {}})
    assert (skip.kind, skip.reason, skip.amount) == ("enter", "notional", D(4))
    assert held(account) == (0, 0) and account.equity == 250  # no order, no cost
    assert not account.trade(market, exchange, {"R": {X: 5.0 / 125}, "D": {}})  # exactly 5
    assert held(account)[0] == D("0.5")


def test_a_target_below_one_step_is_reported():
    market, account, exchange = setup(prices=(10000, 10000))
    [skip] = account.trade(market, exchange, {"R": {X: 0.2}, "D": {}})  # 25 USDT, step 1,000
    assert (skip.reason, skip.amount) == ("quantity", D(25))
    assert not exchange.position


def test_small_additions_wait_and_small_reductions_go():
    market, account, exchange = setup(d="5")
    [skip] = account.trade(market, exchange, {"R": None, "D": weight(5.4)})
    assert (skip.kind, skip.amount) == ("add", D(4)) and held(account)[1] == 5
    assert not account.trade(market, exchange, {"R": None, "D": weight(4.8)})
    assert held(account)[1] == D("4.8")
    account.settle(market, 1)
    assert not account.trade(market, exchange, {"R": None, "D": {}})
    assert held(account)[1] == 0 and not exchange.position


def test_a_skipped_strategy_does_not_move_the_other():
    market, account, exchange = setup(r="3")
    skips = account.trade(market, exchange, {"R": None, "D": weight(0.4)})
    assert len(skips) == 1 and held(account) == (3, 0)
    assert account.books["R"].equity == account.books["D"].equity == 125


# --- both strategies in one symbol ----------------------------------------------------------


def test_same_direction_exit_leaves_the_other_book_alone():
    market, account, exchange = setup(r="2", d="3")
    before = json.dumps(account.dump()["books"]["R"])
    account.trade(market, exchange, {"R": None, "D": {}})
    assert held(account) == (2, 0) and exchange.position == {X: D(2)}
    assert json.dumps(account.dump()["books"]["R"]) == before
    assert account.orders[f"D-0-{X}"].reduce_only


def test_opposite_directions_meet_only_on_the_exchange():
    market, account, exchange = setup()
    account.trade(market, exchange, {"R": weight(2), "D": weight(-5)})
    assert held(account) == (2, -5) and exchange.position == {X: D(-3)}
    assert account.books["R"].fees > 0 and account.books["D"].fees > 0  # nothing is netted


def test_a_close_that_grows_the_net_is_an_ordinary_order():
    """R sells 2 while the net is short 3: reduce-only would be refused."""
    market, account, exchange = setup(r="2", d="-5")
    account.trade(market, exchange, {"R": {}, "D": weight(-5)})
    assert held(account) == (0, -5) and exchange.position == {X: D(-5)}
    assert not account.orders[f"R-0-{X}"].reduce_only


def test_a_new_position_gets_no_exemption_for_shrinking_the_net():
    market, account, exchange = setup(r="9")
    [skip] = account.trade(market, exchange, {"R": None, "D": weight(-0.4)})
    assert (skip.kind, skip.reason) == ("enter", "notional") and held(account) == (9, 0)


def test_a_close_through_zero_is_not_trimmed():
    """R sells 10 while the net is long 2: reduce-only would sell 2 and lose 8."""
    market, account, exchange = setup(r="10", d="-8")
    account.trade(market, exchange, {"R": {}, "D": weight(-8)})
    assert held(account) == (0, -8) and exchange.position == {X: D(-8)}
    assert not account.orders[f"R-0-{X}"].reduce_only


def test_a_small_close_that_grows_the_net_waits_until_it_can():
    market, account, exchange = setup(r="0.4", d="-5")
    [skip] = account.trade(market, exchange, {"R": {}, "D": weight(-5)})
    assert (skip.strategy, skip.kind, skip.reason) == ("R", "exit", "notional")
    assert held(account) == (D("0.4"), -5)
    account.settle(market, 1)
    account.trade(market, exchange, {"R": None, "D": {}})  # D leaves, R keeps its own
    assert held(account) == (D("0.4"), 0)
    account.settle(market, 2)
    account.trade(market, exchange, {"R": {}, "D": {}})
    assert held(account) == (0, 0) and not exchange.position


def test_reductions_go_first_and_later_orders_see_the_new_net():
    """D closes its short first, so R's small exit then shrinks the net."""
    market, account, exchange = setup(r="0.4", d="-0.6")
    skips = account.trade(market, exchange, {"R": {}, "D": {}})
    assert [s.strategy for s in skips] == ["R"]  # R comes first and would grow the short
    account.settle(market, 1)
    assert held(account) == (D("0.4"), 0)
    orders, _ = account.wanted(market, exchange.specs, {"R": weight(3), "D": {}})
    assert [o.kind for o in orders] == ["add"]
    market, account, exchange = setup(r="1", d="1")
    orders, _ = account.wanted(market, exchange.specs, {"R": weight(3), "D": {}})
    assert [(o.strategy, o.kind) for o in orders] == [("D", "exit"), ("R", "add")]


def test_a_flip_is_one_order_and_needs_the_minimum():
    market, account, exchange = setup(d="3")
    account.trade(market, exchange, {"R": None, "D": weight(-2)})
    assert held(account)[1] == -2 and account.orders[f"D-0-{X}"].quantity == -5
    market, account, exchange = setup(d="0.2")
    [skip] = account.trade(market, exchange, {"R": None, "D": weight(-0.2)})
    assert (skip.kind, skip.amount) == ("flip", D(4)) and held(account)[1] == D("0.2")


# --- executions -----------------------------------------------------------------------------


def sent(account, market, targets):
    orders, _ = account.wanted(market, {X: SPEC}, targets)
    for order in orders:
        assert account.judge(order, SPEC) is None
    return [o.id for o in orders]


def test_partial_and_repeated_executions_go_to_their_order():
    market, account, _ = setup()
    r, d = sent(account, market, {"R": weight(4), "D": weight(6)})
    account.fill(d, "a", D(2), 0.001)
    account.fill(r, "b", D("1.5"), 0.001)
    account.fill(d, "a", D(2), 0.001)  # the same report again
    assert held(account) == (D("1.5"), 2) and account.net() == {X: D("3.5")}
    assert account.books["D"].fees == D("0.02")
    for bad in ("4.1", "-1", "0"):
        with pytest.raises(rules.Hold, match="not ordered"):
            account.fill(d, "c", D(bad), 0.001)
    with pytest.raises(rules.Hold, match="no order of ours"):
        account.fill("manual", "1", D(1), 0.001)
    account.settle(market, 1)
    with pytest.raises(rules.Hold, match="no order of ours"):
        account.fill(d, "late", D(1), 0.001)


def test_the_same_order_is_not_sent_twice():
    market, account, _ = setup()
    sent(account, market, {"R": weight(4), "D": {}})
    with pytest.raises(rules.Hold, match="already sent"):
        sent(account, market, {"R": weight(4), "D": {}})


@pytest.mark.parametrize("outside", ["4", "0", "-5", "5.1"])
def test_an_unexplained_position_stops_everything(outside):
    _, account, exchange = setup(r="2", d="3")
    exchange.move(X, D(outside))
    with pytest.raises(rules.Hold, match=X):
        account.reconcile(exchange.position)
    assert held(account) == (2, 3)


def test_the_exchange_model_refuses_what_the_real_one_does():
    _, account, exchange = setup(r="2")

    def order(quantity, reduce_only=False):
        return small.Order("o", "R", X, D(quantity), D(10), "enter", reduce_only)

    for bad in (order("0.05"), order("0.55"), order("0.4"), order("1000.1"), order(1, True)):
        with pytest.raises(rules.Hold):
            exchange.send(bad)
    assert exchange.send(order(-3, True)) == -2 and not exchange.position


# --- money ----------------------------------------------------------------------------------


def test_funding_and_price_are_split_by_quantity():
    market, account, _ = setup(prices=(10, 11), r="2", d="-5", rates={(X, 1): 0.01})
    account.settle(market, 1)
    assert account.books["R"].equity == D(125) + 2 - D("0.2")
    assert account.books["D"].equity == D(125) - 5 + D("0.5")
    assert sum(b.funding for b in account.books.values()) == D("0.3")  # the net is short 3


def test_a_delisting_closes_each_book_on_its_own():
    market, account, exchange = setup(prices=(10,), r="2", d="-5", gone=[X])
    assert account.settle(market, 1) == [X]
    assert held(account) == (0, 0)
    assert [account.books[s].equity for s in "RD"] == [D("124.6"), D(124)]
    market, account, exchange = setup(prices=(10,), r="2", d="-5")
    before = account.dump()
    with pytest.raises(rules.Hold, match="no record"):
        account.settle(market, 1)
    assert account.dump() == before


def test_exposure_counts_both_sides_and_stops_above_three():
    market, account, _ = setup(r="20", d="-30")
    assert account.exposure(market) == 2
    account.books["D"].quantity[X] = D(-56)
    with pytest.raises(rules.Hold, match="exposure"):
        account.exposure(market)


def test_an_empty_minimum_becomes_five(tmp_path):
    path = tmp_path / "specs.csv"
    path.write_text(
        "symbol,status,qty_step,min_qty,min_notional,max_market_qty,delivery_ms\n"
        "XUSDT,Closed,100,100,,0,1\n",
        encoding="utf-8",
    )
    assert small.load_specs(path)[X] == small.Spec(D(100), D(100), D(5), D(0))


# --- stopping and going on ------------------------------------------------------------------


def test_a_stop_between_two_orders_is_repeated_from_the_state_before_them():
    """Settle once, save, trade. A Hold halfway must not leave half of the orders behind."""
    names = ["AUSDT", "BUSDT"]
    specs = dict.fromkeys(names, SPEC)
    targets = {"R": {"AUSDT": 0.2}, "D": {"AUSDT": 0.2, "BUSDT": -0.3}}

    class Broken(Fake):
        def daily_turnover(self, symbol, hour):
            return float("nan") if symbol == "BUSDT" else 3e8

    def settled():
        account = small.SmallAccount.start(D(250), 0)
        account.settle(Fake(prices), 1)
        return account, small.Exchange(specs)

    prices = {c: (10, 11, 12) for c in names}
    account, exchange = settled()
    saved = json.dumps(account.dump())
    with pytest.raises(rules.Hold, match="turnover"):
        account.trade(Broken(prices), exchange, targets)
    assert exchange.position and json.dumps(account.dump()) != saved  # it did stop halfway

    again, exchange = small.SmallAccount.load(json.loads(saved)), small.Exchange(specs)
    for symbol, quantity in again.net().items():
        exchange.move(symbol, quantity)
    again.trade(Fake(prices), exchange, targets)
    straight, other = settled()
    straight.trade(Fake(prices), other, targets)
    assert again.dump() == straight.dump() and exchange.position == other.position
    with pytest.raises(rules.Hold, match="expected hour"):
        again.settle(Fake(prices), 1)  # the same hour is never settled twice


def test_new_limits_that_do_not_fit_the_holding_stop():
    market, account, exchange = setup(r="1.5")
    exchange.specs = {X: small.Spec(D(1), D(1), D(5), D(1000))}
    with pytest.raises(rules.Hold, match="refuses this quantity"):
        account.trade(market, exchange, {"R": {}, "D": {}})
    assert held(account) == (D("1.5"), 0)


def test_a_coin_without_limits_stops_before_any_order():
    market, account, exchange = setup()
    exchange.specs = {}
    with pytest.raises(rules.Hold, match="no contract limits"):
        account.trade(market, exchange, {"R": weight(2), "D": {}})
    assert not account.orders and not exchange.position


# --- long random run ------------------------------------------------------------------------

COINS = ["AUSDT", "BUSDT", "CUSDT"]


def random_world(seed, hours=400):
    rng = np.random.default_rng(seed)
    prices = {c: 10 * np.exp(rng.normal(0, 0.01, hours).cumsum()) for c in COINS}
    rates = {(c, h): float(rng.normal(0, 1e-3)) for c in COINS for h in range(0, hours, 8)}
    targets = []
    for h in range(hours - 1):
        r = {c: float(rng.choice([0, 0.02, 0.1, 0.3])) for c in COINS} if h % 24 == 0 else None
        d = {c: float(rng.choice([0, 0, 0.05, -0.05, 0.4, -0.4])) for c in COINS}
        targets.append({"R": r, "D": d})
    return Fake(prices, rates), targets


@pytest.mark.parametrize("seed", range(5))
def test_random_orders_keep_every_rule(seed):
    """Two strategies in the same coins, both directions, checked against the exchange alone."""
    market, targets = random_world(seed)
    exchange = small.Exchange(dict.fromkeys(COINS, SPEC))
    account, cash, last = small.SmallAccount.start(D(250), 0), D(250), {}
    opposite = 0
    for hour, target in enumerate(targets):
        if hour:
            account.settle(market, hour)
            for c, q in last.items():  # one pooled account that never heard of strategies
                now, before = (small.exact(market.prices[c][h]) for h in (hour, hour - 1))
                cash += q * (now - before) - q * before * small.exact(
                    market.funding(c, hour) or 0.0
                )
        old = {s: dict(b.quantity) for s, b in account.books.items()}
        money = {s: b.equity for s, b in account.books.items()}
        skips = account.trade(market, exchange, target)
        for o in account.orders.values():
            amount = abs(o.quantity) * o.price
            cash -= amount * small.exact(rules.cost_rate(3e8))
            assert o.filled == o.quantity and (amount >= 5 or o.reduce_only)
        for s in skips:
            same = account.books[s.strategy].quantity.get(s.symbol, D(0))
            assert same == old[s.strategy].get(s.symbol, D(0))
        assert account.net() == exchange.position
        r, d = (account.books[s].quantity for s in "RD")
        opposite += any(r[c] * d[c] < 0 for c in r.keys() & d.keys())
        for o in account.orders.values():  # a sent order lands on the target, never above it
            share = small.exact(target[o.strategy].get(o.symbol, 0.0))
            gap = money[o.strategy] * share / o.price
            gap -= account.books[o.strategy].quantity.get(o.symbol, D(0))
            assert abs(gap) < SPEC.step and gap * share >= 0
        last = dict(exchange.position)
        assert abs(account.equity - cash) < D("1e-18")
        if hour == 200:
            account = small.SmallAccount.load(json.loads(json.dumps(account.dump())))
    assert opposite > 20


def test_replay_without_limits_is_the_plain_account():
    """The hourly loop, against the ledger that 22a already checked."""
    market, targets = random_world(9, 170)
    weeks = [{"hour": 0, "factor": 1.5, "weights": {"AUSDT": 0.3, "BUSDT": 0.1}}]

    def confidence(hour, factor):
        return {c: w * factor for c, w in targets[hour]["D"].items()}

    fine = dict.fromkeys(COINS, study.FINE)
    got = study.run(market, weeks, 169, confidence, 250, fine)
    plain = study.study.replay(market, weeks, 169, confidence)
    np.testing.assert_allclose(got["values"], plain["values"], rtol=0, atol=1e-9)
    assert got["report"]["성과"]["최대낙폭%"] == pytest.approx(100 * plain["mdd"], abs=1e-7)
    limited = study.run(market, weeks, 169, confidence, 250, dict.fromkeys(COINS, SPEC))
    assert limited["report"]["건너뜀"] and not limited["report"]["끝에 남은 수량"]
