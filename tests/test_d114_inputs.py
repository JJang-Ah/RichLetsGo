"""D114 PR 1: frozen boundaries, guards, metadata bundle, weekly lists, collection, audit."""

import importlib.util
import random
import sqlite3
from decimal import Decimal
from pathlib import Path

import pytest
from d98_fixtures import dataset
from d114_fixtures import (
    OLD,
    START,
    TINY_COIN,
    TINY_STOCK,
    Exchange,
    FakeD98,
    W,
    client,
    evidence,
    hour_candle,
    item,
    pool,
    stock,
    table,
)

from richletsgo.backtest.codec import digest, encode
from richletsgo.marketdata.bybit_public import BybitApiError, TransportError
from richletsgo.research.d98.store import Store as D98Store
from richletsgo.research.d114 import bundle as metadata
from richletsgo.research.d114 import pipeline
from richletsgo.research.d114.audit import (
    Findings,
    audit_inputs,
    check_items,
    check_marks,
    item_states,
)
from richletsgo.research.d114.collect import Collector, signal_spans
from richletsgo.research.d114.contracts import Contract, ContractId, coin_pool, stock_population
from richletsgo.research.d114.d98 import verified_d98
from richletsgo.research.d114.evidence import parse_evidence
from richletsgo.research.d114.guard import ObservationIncident
from richletsgo.research.d114.rules import (
    COIN,
    COMMON_HASH,
    DAY,
    FIVE,
    HOUR,
    RULE_FILES,
    SEAL,
    SNAPSHOT_AT,
    STOCK,
    WEEK,
    InputError,
    common_hash,
    epoch,
    verify_rules,
)
from richletsgo.research.d114.selection import first_hours, weekly_lists
from richletsgo.research.d114.settlements import check_settlements, window_changes
from richletsgo.research.d114.store import Store, plain

ROOT = Path(__file__).resolve().parents[1]
URL = "https://api.bybit.com"
A = ContractId("SYNAUSDT", OLD)


def contracts(*ids, delist=None):
    return {i: Contract(i, i.symbol, delist) for i in ids}


# --- rules -----------------------------------------------------------------------------------


def test_registered_documents_match_the_common_hash_and_edits_are_refused():
    documents = {name: (ROOT / name).read_bytes().replace(b"\r\n", b"\n") for name in RULE_FILES}
    assert common_hash(documents) == COMMON_HASH == verify_rules(ROOT)
    documents[RULE_FILES[0]] += b" "
    assert common_hash(documents) != COMMON_HASH


def test_week_grid_and_windows():
    coin = [w for _, w in COIN.weeks()]
    assert (len(coin), coin[0], coin[-1]) == (249, epoch("2021-12-27"), epoch("2026-09-28"))
    stocks = [w for _, w in STOCK.weeks()]
    assert stocks[0] == epoch("2026-05-25") and stocks[14] == epoch("2026-08-31")
    assert stocks[15:] == [epoch("2026-12-14"), epoch("2026-12-21")]
    for segment, week in STOCK.weeks():
        assert STOCK.segment_of(week - 30 * DAY, week) is segment
    with pytest.raises(ValueError):
        STOCK.segment_of(SEAL[0] - HOUR, SEAL[0] + HOUR)


# --- guard -----------------------------------------------------------------------------------


def bars_url(symbol, start, last, interval="5", path="kline"):
    return (
        f"{URL}/v5/market/{path}?category=linear&symbol={symbol}&interval={interval}"
        f"&start={start}&end={last}&limit=1000"
    )


def test_coin_guard_blocks_everything_outside_the_design_pool():
    exchange = Exchange(COIN)
    guard, _ = client(exchange, COIN, {"SYNAUSDT"})
    guard.allow_prices(contracts(A).values())
    t = epoch("2024-01-01")
    refused = [
        bars_url("SYNJUDGEUSDT", t, t),
        bars_url("SYNAUSDT", t, t, "60"),
        bars_url("SYNAUSDT", epoch("2021-10-31"), epoch("2021-10-31")),
        bars_url("SYNAUSDT", COIN.segments[0].data[1], COIN.segments[0].data[1]),
        bars_url("SYNAUSDT", OLD - FIVE, OLD - FIVE),
        bars_url("SYNAUSDT", t, t).replace("api.bybit.com", "example.com"),
        f"{URL}/v5/market/instruments-info?category=linear&symbol=SYNJUDGEUSDT",
        f"{URL}/v5/market/instruments-info?category=linear&status=Trading&limit=1000",
        f"{URL}/v5/market/risk-limit?category=linear&symbol=SYNJUDGEUSDT",
        f"{URL}/v5/market/risk-limit?category=linear",
        f"{URL}/v5/market/tickers?category=linear&symbol=SYNAUSDT",
        f"{URL}/v5/market/funding/history?category=linear&symbol=SYNAUSDT"
        f"&startTime={t}&endTime={t}&limit=200",
    ]
    for url in refused:
        with pytest.raises(ValueError):
            guard.get(url, 1)
    assert exchange.calls == []
    guard.get(bars_url("SYNAUSDT", W, W), 1)
    with pytest.raises(ValueError):
        guard.allow_metadata({"SYNJUDGEUSDT"})
    with pytest.raises(ValueError):
        guard.allow_prices(contracts(ContractId("SYNJUDGEUSDT", OLD)).values())


def test_stock_guard_seals_d104_and_the_t0_day_on_every_series():
    exchange = Exchange(STOCK)
    guard, _ = client(exchange, STOCK)
    guard.allow_metadata({"SYNAUSDT"})
    guard.allow_prices(contracts(ContractId("SYNAUSDT", epoch("2026-05-01"))).values())
    start, end = SEAL
    for path, interval, width in (
        ("kline", "5", FIVE),
        ("kline", "60", HOUR),
        ("mark-price-kline", "5", FIVE),
    ):
        guard.get(bars_url("SYNAUSDT", start - 3 * width, start - width, interval, path), 1)
        guard.get(bars_url("SYNAUSDT", end, end, interval, path), 1)
        for first, last in (
            (start - width, start),
            (start, start),
            (epoch("2026-11-11"), epoch("2026-11-11")),
            (end - width, end),
        ):
            with pytest.raises(ValueError):
                guard.get(bars_url("SYNAUSDT", first, last, interval, path), 1)

    def funding(first, last):
        return (
            f"{URL}/v5/market/funding/history?category=linear&symbol=SYNAUSDT"
            f"&startTime={first}&endTime={last}&limit=200"
        )

    guard.get(funding(start - DAY, start - 1), 1)
    guard.get(funding(end, end + DAY), 1)
    for first, last in ((start - DAY, start), (end - 1, end)):
        with pytest.raises(ValueError):
            guard.get(funding(first, last), 1)
    assert len(exchange.calls) == 8


def test_every_retry_passes_the_guard_again():
    exchange = Exchange(TINY_COIN)
    guard, api = client(exchange, TINY_COIN, {"SYNAUSDT"}, attempts=3)
    guard.allow_prices(contracts(A).values())

    def fail(tail, q, rows):
        guard.allow_prices([])
        raise TransportError("reset")

    exchange.edit = fail
    with pytest.raises(ValueError, match="listing round"):
        api.bars("trade", A, "5", W, W)
    assert len(exchange.calls) == 1


def test_prices_stay_inside_one_listing_round():
    old, new = ContractId("SYNAUSDT", W - 20 * DAY), ContractId("SYNAUSDT", W)
    exchange = Exchange(TINY_STOCK)
    guard, _ = client(exchange, TINY_STOCK)
    guard.allow_metadata({"SYNAUSDT"})
    guard.allow_prices([Contract(old, "a", W - 10 * DAY), Contract(new, "b")])
    guard.get(bars_url("SYNAUSDT", W - 11 * DAY, W - 10 * DAY - FIVE), 1)
    for first, last in ((W - 11 * DAY, W - 10 * DAY), (W - 5 * DAY, W - 5 * DAY), (W - FIVE, W)):
        with pytest.raises(ValueError):
            guard.get(bars_url("SYNAUSDT", first, last), 1)


def test_response_outside_the_request_is_an_incident_without_values(tmp_path):
    exchange = Exchange(TINY_COIN)
    guard, api = client(exchange, TINY_COIN, {"SYNAUSDT"})
    guard.allow_prices(contracts(A).values())
    exchange.edit = lambda tail, q, rows: [[str(W + DAY), "77.7", "77.7", "77.7", "77.7", "1", "1"]]
    store = Store(tmp_path / "d114-coin.sqlite", TINY_COIN)
    with pytest.raises(ObservationIncident) as caught:
        Collector(store, api).bar_page("trade5", A, W, W + HOUR - FIVE)
    assert "77.7" not in encode(caught.value.details)
    logged = [r[0] for r in store.db.execute("SELECT value FROM log")]
    assert len(logged) == 1 and "77.7" not in logged[0]
    assert store.times("trade5", A, START, W + WEEK) == []
    store.close()


# --- evidence --------------------------------------------------------------------------------


def row(**values):
    return {"symbol": "SYNAUSDT", "launch": OLD, "notice": "n1", **values}


@pytest.mark.parametrize(
    "bad",
    [
        {"splits": [row(effective=W, new=2, old=1, price="10")]},
        {"splits": [row(effective=W, new=2, old=2)]},
        {"halts": [row(start=W, end=W)]},
        {"halts": [row(start=SEAL[0] + DAY, end=SEAL[0] + 2 * DAY)]},
        {"halts": [row(start=SEAL[0] - DAY, end=SEAL[1] + DAY)]},
        {
            "funding_changes": [
                row(published=W, effective=SEAL[0] + 1, interval=HOUR, first=SEAL[1])
            ]
        },
        {"past_contracts": [row(delist=SEAL[0] + DAY, type="stock", region="US")]},
        {"past_contracts": [row(delist=W, type="stock", region="KR")]},
        {"funding_changes": [row(published=SEAL[0], effective=W, interval=HOUR, first=W)]},
        {"funding_changes": [row(published=W, effective=W, interval=HOUR, first=SEAL[0])]},
        {
            "funding_changes": [
                row(published=W, effective=SEAL[0], interval=HOUR, first=SEAL[1]),
            ]
        },
        {
            "funding_changes": [
                row(published=W, effective=SEAL[0] - 1, interval=HOUR, first=SEAL[1]),
            ]
        },
        {
            "funding_changes": [
                row(published=W, effective=W, interval=HOUR, first=W),
                row(published=W, effective=W, interval=2 * HOUR, first=W),
            ]
        },
        {"halts": [row(start=SEAL[0], end=SEAL[0] + 1)]},
        {"no_copies": [row(item="price")]},
        {"no_copies": [row(item="mark", value="10")]},
        {"sources_checked": []},
        {"checked_at": ""},
        {"covered": [STOCK.segments[0].data[0] + 1, STOCK.segments[-1].data[1]]},
        {"unexpected": []},
    ],
)
def test_evidence_refuses_values_gaps_and_sealed_times(bad):
    with pytest.raises(InputError):
        parse_evidence(table(STOCK, **bad), STOCK)


def test_sealed_split_notice_without_prices_is_allowed():
    found = evidence(STOCK, splits=[row(effective=SEAL[0] + DAY, new=3, old=1)])
    assert found.splits[A] == [(SEAL[0] + DAY, 3, 1)]


def test_an_end_at_the_seal_start_is_outside_the_seal():
    found = evidence(
        STOCK,
        halts=[row(start=SEAL[0] - DAY, end=SEAL[0]), row(start=SEAL[1], end=SEAL[1] + DAY)],
        past_contracts=[row(delist=SEAL[0], type="stock", region="US")],
    )
    assert found.halts[A][0] == (SEAL[0] - DAY, SEAL[0]) and found.past[0].delist == SEAL[0]


# --- metadata bundle -------------------------------------------------------------------------


class Clock:
    def __init__(self, step=1):
        self.now, self.step = epoch("2027-01-01"), step

    def __call__(self):
        self.now += self.step
        return self.now


def coin_setup(*rows, closed=(), launch=OLD):
    exchange = Exchange(TINY_COIN)
    exchange.trading, exchange.closed = list(rows), list(closed)
    source = pool(
        ("SYNAUSDT", launch, "SYNA", None),
        ("SYNBUSDT", OLD, "SYNB", None),
        ("SYNOLDUSDT", OLD, "SYNOLD", W),
        ("SYNJUDGEUSDT", OLD, "SYNJUDGE", None, "JUDGMENT"),
    )
    _, api = client(exchange, TINY_COIN, coin_pool(source)[0])
    return exchange, api, source


def test_coin_bundle_brackets_f_and_never_asks_for_closed_or_judgment_contracts():
    exchange, api, source = coin_setup(item("SYNAUSDT"), item("SYNBUSDT", status="Delivering"))
    taken = metadata.coin_bundle(api, source, Clock())
    assert list(metadata.coin_contracts(taken)) == [A]
    assert {r["symbol"]: r["included"] for r in taken["contracts"]} == {
        "SYNAUSDT": True,
        "SYNBUSDT": False,
        "SYNOLDUSDT": False,
    }
    assert taken["first_request"] < taken["F"] < taken["second_pass_end"]
    assert taken["status_counts"] == {"Trading": 1, "Delivering": 1, "Closed": 1}
    assert {q["symbol"] for _, q in exchange.calls} == {"SYNAUSDT", "SYNBUSDT"}
    assert sum(tail == "instruments-info" for tail, _ in exchange.calls) == 4


def test_relisted_symbol_does_not_revive_the_old_round():
    relisted = item("SYNBUSDT", W)
    ended = item("SYNBUSDT", OLD, "Closed", W - DAY)
    _, api, source = coin_setup(item("SYNAUSDT"), relisted, closed=[ended])
    taken = metadata.coin_bundle(api, source, Clock())
    assert list(metadata.coin_contracts(taken)) == [A]
    assert next(r for r in taken["contracts"] if r["symbol"] == "SYNBUSDT")["delist"] == W - DAY


@pytest.mark.parametrize(
    "rows,closed",
    [
        ([], []),  # unknown
        ([item("SYNBUSDT", W)], []),  # new round, old end unproven
        ([item("SYNBUSDT", OLD - DAY)], []),  # contradicts the pool
        ([], [item("SYNBUSDT", OLD, "Closed", 0)]),  # closed without an end
        ([item("SYNBUSDT", end=W)], []),  # Trading after its end
    ],
)
def test_unproven_status_stops_the_freeze(rows, closed):
    _, api, source = coin_setup(item("SYNAUSDT"), *rows, closed=closed)
    with pytest.raises(InputError):
        metadata.coin_bundle(api, source, Clock())


@pytest.mark.parametrize("status", [None, "", " ", "None", "trading", "Suspended"])
def test_the_same_unknown_status_twice_is_not_a_reason_to_exclude(status):
    _, api, source = coin_setup(item("SYNAUSDT"), item("SYNBUSDT", status=status))
    with pytest.raises(InputError, match="unknown status"):
        metadata.coin_bundle(api, source, Clock())
    exchange = Exchange(TINY_STOCK)
    exchange.trading = [stock("SYNAUSDT"), stock("SYNBUSDT", status=status)]
    guard, api = client(exchange, TINY_STOCK)
    with pytest.raises(InputError, match="unknown status"):
        metadata.stock_bundle(api, guard, Clock())


@pytest.mark.parametrize(
    "changed,message",
    [
        ({"marketRegion": "KR"}, "around F"),
        ({"symbolType": "ETF"}, "around F"),
        ({"settleCoin": "USDC"}, "around F"),
        ({"marketRegion": None}, "not guessed"),
        ({"marketRegion": ""}, "not guessed"),
    ],
)
def test_stock_membership_change_only_in_the_second_pass_stops(changed, message):
    exchange = Exchange(TINY_STOCK)
    exchange.trading = [stock("SYNAUSDT"), stock("SYNBUSDT")]
    guard, api = client(exchange, TINY_STOCK)

    def edit(tail, q, rows):
        asked = sum(c[1].get("status") == "Trading" for c in exchange.calls)
        late = q.get("status") == "Trading" and asked == 2
        return [rows[0], rows[1] | changed] if late else rows

    exchange.edit = edit
    with pytest.raises(InputError, match=message):
        metadata.stock_bundle(api, guard, Clock())


def test_change_around_f_and_slow_bundles_are_discarded():
    exchange, api, source = coin_setup(item("SYNAUSDT"), item("SYNBUSDT"))

    def edit(tail, q, rows):
        seen = [c for c in exchange.calls if c[0] == tail and c[1]["symbol"] == "SYNAUSDT"]
        if tail == "instruments-info" and q["symbol"] == "SYNAUSDT" and len(seen) == 2:
            return [item("SYNAUSDT", status="Delivering")]
        return rows

    exchange.edit = edit
    with pytest.raises(InputError, match="around F"):
        metadata.coin_bundle(api, source, Clock())
    _, api, source = coin_setup(item("SYNAUSDT"), item("SYNBUSDT"))
    with pytest.raises(InputError, match="30 minutes"):
        metadata.coin_bundle(api, source, Clock(step=5 * 60_000))


def test_a_second_bundle_or_other_evidence_cannot_mix_with_the_first(tmp_path):
    store = Store(tmp_path / "d114-coin.sqlite", TINY_COIN)
    first = {"market": "coin", "contracts": [], "F": 1}
    store.save_document("bundle", first)
    with pytest.raises(ValueError, match="new database"):
        store.save_document("bundle", first | {"F": 2})
    with pytest.raises(InputError, match="another metadata bundle"):
        pipeline.population(store, evidence(TINY_COIN, "other"))
    pipeline.population(store, evidence(TINY_COIN, digest(first)))
    halted = evidence(TINY_COIN, digest(first), halts=[row(start=W, end=W + HOUR)])
    with pytest.raises(ValueError, match="evidence mismatch"):
        pipeline.population(store, halted)
    store.close()


def test_stock_population_keeps_rounds_apart_and_never_guesses():
    current, ended = stock("SYNXUSDT", W), stock("SYNGONEUSDT", OLD, "Closed", W)
    earlier = Contract(ContractId("SYNXUSDT", OLD), "x", W - DAY, "notice")
    found = stock_population(
        [current, stock("SYNKRUSDT", region="KR"), stock("SYNETFUSDT", kind="ETF")],
        [ended],
        [current, ended],
        [earlier],
    )
    assert [(c.id.symbol, c.id.launch, c.delist) for c in found.values()] == [
        ("SYNGONEUSDT", OLD, W),
        ("SYNXUSDT", OLD, W - DAY),
        ("SYNXUSDT", W, None),
    ]
    overlapping = Contract(ContractId("SYNXUSDT", OLD), "x", W + DAY, "notice")
    contradictory = Contract(ContractId("SYNGONEUSDT", OLD), "x", W + DAY, "notice")
    no_region = {k: v for k, v in ended.items() if k != "marketRegion"}
    for args in (
        ([current], [], [current, ended], []),
        ([current], [no_region], [], []),
        ([current], [ended], [], [overlapping]),
        ([current], [ended], [], [contradictory]),
        ([], [stock("SYNGONEUSDT", OLD, "Closed", 0)], [], []),
    ):
        with pytest.raises(InputError):
            stock_population(*args)


def excluded(contract, reason="no official source"):
    return {
        "symbol": contract.symbol,
        "launch": contract.launch,
        "notice": "searched",
        "reason": reason,
    }


def test_unproven_stocks_leave_before_the_lists_and_only_by_name():
    moved, joined = stock("SYNOLDUSDT", SNAPSHOT_AT - DAY), stock("SYNNEWUSDT", SNAPSHOT_AT - DAY)
    kept = stock("SYNXUSDT", SNAPSHOT_AT - DAY)
    ids = [ContractId(s, SNAPSHOT_AT - DAY) for s in ("SYNOLDUSDT", "SYNNEWUSDT", "SYNXUSDT")]
    found = stock_population([joined, kept], [], [moved, kept], [], ids[:2])
    assert list(found) == ids[2:]
    with pytest.raises(InputError, match="disappeared"):
        stock_population([joined, kept], [], [moved, kept], [], ids[1:2])
    with pytest.raises(InputError, match="no US stocks in the preserved list"):
        stock_population([joined, kept], [], [moved, kept], [], ids[:1])
    with pytest.raises(InputError, match="no candidates"):
        stock_population([kept], [], [kept], [], [ContractId("SYNXUSDT", 1)])
    # Listed after the preserved list: nothing to compare, nothing to exclude.
    later = stock("SYNLATEUSDT", SNAPSHOT_AT + DAY)
    assert len(stock_population([later, kept], [], [kept], [])) == 2


def test_an_unproven_coin_is_never_asked_for_and_the_next_one_moves_up(tmp_path):
    exchange, api, source = coin_setup(item("SYNAUSDT"), item("SYNBUSDT"))
    store = Store(tmp_path / "d114-coin.sqlite", TINY_COIN)
    taken = metadata.coin_bundle(api, source, Clock())
    store.save_document("bundle", taken)
    proof = evidence(TINY_COIN, digest(taken), excluded=[excluded(A)])
    assert proof.excluded == {A: "no official source"}
    d98 = FakeD98({"SYNAUSDT": "900000", "SYNBUSDT": "400000"})
    found = pipeline.population(store, proof)
    assert names(pipeline.select(store, found, proof, d98)["weeks"][0]) == ["SYNBUSDT"]
    exchange.calls.clear()
    pipeline.collect_selected(Collector(store, api), api._transport, found, proof, d98)
    assert {q["symbol"] for _, q in exchange.calls} == {"SYNBUSDT"}
    with pytest.raises(InputError, match="no candidates"):
        metadata.coin_contracts(taken, [ContractId("SYNZUSDT", OLD)])
    store.close()


@pytest.mark.parametrize("rows", [[excluded(A), excluded(A)], [excluded(A, " ")]])
def test_an_exclusion_needs_one_reason(rows):
    with pytest.raises(InputError, match="exactly one"):
        evidence(TINY_COIN, excluded=rows)


# --- weekly lists ----------------------------------------------------------------------------


def hourly(values):
    """Hourly turnover text per symbol; a value may be a function of time."""

    def get(contract, start, end):
        value = values[contract.symbol]
        out = {t: value(t) if callable(value) else value for t in range(start, end, HOUR)}
        return {t: v for t, v in out.items() if v is not None}

    return get


def daily(amount):
    return lambda t: amount if t % DAY == 0 else "0"


def lists(values, found=None, market=TINY_COIN, proof=None):
    found = found or contracts(*(ContractId(s, OLD) for s in values))
    return weekly_lists(market, found.values(), hourly(values), proof or evidence(market))[0]


def names(week):
    return [s["symbol"] for s in week["selected"]]


def test_rank_ties_floor_and_refill():
    exact, below = daily("5000000"), daily("4999999.99")
    values = {"SYNCUSDT": "300000", "SYNBUSDT": "300000", "SYNAUSDT": exact, "SYNDUSDT": below}
    week = lists(values)
    assert names(week) == ["SYNBUSDT", "SYNCUSDT"] and week["eligible"] == 3
    assert week["rejected"] == {"low_turnover": 1}
    # Without the first-ranked contract the next eligible one moves up.
    del values["SYNBUSDT"]
    week = lists(values)
    assert names(week) == ["SYNCUSDT", "SYNAUSDT"] and week["vacant"] == 0
    del values["SYNAUSDT"]
    week = lists(values)
    assert names(week) == ["SYNCUSDT"] and week["vacant"] == 1


def test_nine_eligible_coins_leave_one_slot_empty():
    values = {f"SYN{i}USDT": "300000" for i in range(9)}
    found = contracts(*(ContractId(s, epoch("2021-11-01")) for s in values))
    week = weekly_lists(COIN, found.values(), hourly(values), evidence())[0]
    assert len(week["selected"]) == 9 and week["vacant"] == 1


def test_one_contract_per_asset_keeps_the_larger_turnover():
    ids = [ContractId(s, OLD) for s in ("SYNAUSDT", "SYNBUSDT", "SYNCUSDT")]
    found = {i: Contract(i, "SAME" if i.symbol != "SYNCUSDT" else "C") for i in ids}
    week = lists({"SYNAUSDT": "300000", "SYNBUSDT": "400000", "SYNCUSDT": "250000"}, found)
    assert names(week) == ["SYNBUSDT", "SYNCUSDT"] and week["rejected"] == {"duplicate_asset": 1}


def test_nothing_from_w_onward_is_read_for_the_list():
    seen = []

    def get(contract, start, end):
        seen.append((start, end))
        return {t: "300000" for t in range(start, end, HOUR)}

    weekly_lists(TINY_COIN, contracts(A).values(), get, evidence(TINY_COIN))
    assert seen == [(W - 30 * DAY, W)]


def test_listing_day_is_partial_and_ended_stocks_stay_until_their_end():
    values = {"SYNAUSDT": "300000"}
    late = contracts(ContractId("SYNAUSDT", W - 30 * DAY + 1))
    assert lists(values, late)["rejected"] == {"short_history": 1}
    exact = contracts(ContractId("SYNAUSDT", W - 30 * DAY))
    assert names(lists(values, exact)) == ["SYNAUSDT"]
    proof = evidence(TINY_STOCK)
    alive = contracts(A, delist=W + 1)
    assert names(lists(values, alive, TINY_STOCK, proof)) == ["SYNAUSDT"]
    ended = contracts(A, delist=W)
    assert lists(values, ended, TINY_STOCK, proof)["rejected"] == {"not_trading": 1}


def test_missing_hour_needs_an_announced_halt():
    gap = W - 5 * DAY
    values = {"SYNAUSDT": lambda t: None if t == gap else "300000"}
    with pytest.raises(InputError, match="unproven missing hour"):
        lists(values)
    partial = evidence(TINY_COIN, halts=[row(start=gap, end=gap + HOUR - 1)])
    with pytest.raises(InputError):
        lists(values, proof=partial)
    proof = evidence(TINY_COIN, halts=[row(start=gap, end=gap + HOUR)])
    assert lists(values, proof=proof)["selected"][0]["turnover_30d"] == Decimal(719 * 300000)
    at_open = evidence(TINY_COIN, halts=[row(start=W, end=W + HOUR)])
    assert lists({"SYNAUSDT": "300000"}, proof=at_open)["rejected"] == {"halted": 1}


def test_hours_between_listing_and_first_bar_are_short_history_not_a_gap():
    launch, first = W - 33 * DAY + 60_000, W - 31 * DAY
    young = ContractId("SYNAUSDT", launch)

    def values(opened, hole=None):
        return hourly({"SYNAUSDT": lambda t: None if t < opened or t == hole else "300000"})

    def starts(get, owner=young):
        return first_hours(TINY_COIN, contracts(owner).values(), get)

    assert starts(values(0)) == {}
    assert starts(values(first)) == {young: first}
    assert starts(values(first, first + HOUR)) == {young: first}  # only the unbroken head
    # Listed before the allowed window: an absent head cannot be told from a lost one.
    assert starts(values(first), ContractId("SYNAUSDT", START - HOUR)) == {}

    def week(opened, hole=None):
        get = values(opened, hole)
        found = [Contract(young, "a", start=starts(get).get(young, 0))]
        return weekly_lists(TINY_COIN, found, get, evidence(TINY_COIN))[0]

    assert names(week(first)) == ["SYNAUSDT"]
    assert names(week(W - 30 * DAY)) == ["SYNAUSDT"]
    assert week(W - 30 * DAY + HOUR)["rejected"] == {"short_history": 1}
    with pytest.raises(InputError, match="unproven missing hour"):
        week(first, W - 5 * DAY)


# --- collection and audit --------------------------------------------------------------------


def coin_run(tmp_path, missing=()):
    exchange, api, source = coin_setup(item("SYNAUSDT"), item("SYNBUSDT"))
    exchange.missing = set(missing)
    store = Store(tmp_path / "d114-coin.sqlite", TINY_COIN)
    taken = metadata.coin_bundle(api, source, Clock())
    store.save_document("bundle", taken)
    proof = evidence(TINY_COIN, digest(taken))
    found = pipeline.population(store, proof)
    d98 = FakeD98({"SYNAUSDT": "400000", "SYNBUSDT": "100"})
    pipeline.select(store, found, proof, d98)
    exchange.calls.clear()
    return exchange, Collector(store, api), found, proof, d98


def test_coin_pipeline_prices_only_selected_contracts_and_resumes(tmp_path):
    exchange, collector, found, proof, d98 = coin_run(tmp_path)
    guard = collector.client._transport
    pipeline.collect_selected(collector, guard, found, proof, d98)
    assert {q["symbol"] for _, q in exchange.calls} == {"SYNAUSDT"}
    assert min(int(q["start"]) for _, q in exchange.calls) == W - WEEK
    store = collector.store
    assert store.times("mark5", A, START, W + WEEK) == list(range(W, W + WEEK, 8 * HOUR))
    count = len(exchange.calls)
    pipeline.collect_selected(collector, guard, found, proof, d98)
    assert len(exchange.calls) == count
    report = pipeline.audit(store, found, proof, d98)["body"]
    assert (report["status"], report["gate2_inputs"], report["problems"]) == ("READY", "READY", [])
    assert report["counts"]["compared"] == 14 * 24 and report["counts"]["settlements"] == 21
    store.freeze("registered")
    with pytest.raises(ValueError, match="frozen"):
        store.save_document("other", {})
    with pytest.raises(ValueError, match="frozen"):
        store.put("trade5", A, [], "page", {})
    store.close()


def test_a_later_first_bar_is_saved_with_the_lists_and_used_by_every_step(tmp_path):
    launch, first = W - 36 * DAY, W - 30 * DAY
    _, api, source = coin_setup(item("SYNAUSDT", launch), item("SYNBUSDT"), launch=launch)
    store = Store(tmp_path / "d114-coin.sqlite", TINY_COIN)
    taken = metadata.coin_bundle(api, source, Clock())
    store.save_document("bundle", taken)
    proof = evidence(TINY_COIN, digest(taken))
    d98 = FakeD98({"SYNAUSDT": "400000", "SYNBUSDT": "100"})
    d98.absent = set(range(launch, first, HOUR))
    whole = d98.turnover
    d98.turnover = lambda *a: {t: v for t, v in whole(*a).items() if t not in d98.absent}
    result = pipeline.select(store, pipeline.population(store, proof), proof, d98)
    assert result["first_hours"] == [{"symbol": "SYNAUSDT", "launch": launch, "first": first}]
    found = pipeline.population(store, proof)
    young = ContractId("SYNAUSDT", launch)
    assert found[young].begin == first and found[young].id == young
    collector = Collector(store, api)
    pipeline.collect_selected(collector, api._transport, found, proof, d98)
    body = pipeline.audit(store, found, proof, d98)["body"]
    assert (body["status"], body["problems"]) == ("READY", [])
    assert body["later_starts"] == {young.text(): first}
    store.close()


def test_coin_audit_separates_conflicts_gaps_and_volume_notes(tmp_path):
    exchange, collector, found, proof, d98 = coin_run(
        tmp_path,
        {("kline", "SYNAUSDT", W + DAY), ("mark-price-kline", "SYNAUSDT", W + 8 * HOUR)},
    )
    guard = collector.client._transport
    pipeline.collect_selected(collector, guard, found, proof, d98)
    d98.changed = {
        W: ("100", "112.51", "99.25", "112", "24", "720000"),
        W + HOUR: ("100.000", "112.50", "99.2500", "112.0", "25", "1"),
    }
    report = pipeline.audit(collector.store, found, proof, d98)["body"]
    assert report["status"] == "INPUT_UNDECIDED"
    assert [(p["kind"], p["at"]) for p in report["problems"]] == [
        ("missing_trade5", W + DAY),
        ("hour_conflict", W),
        ("missing_mark", W + 8 * HOUR),
    ]
    assert report["counts"]["volume_differs"] == report["counts"]["turnover_differs"] == 1
    assert "112.51" not in encode(report)
    # The exchange fills the bars later: only a refresh asks for those pages again.
    exchange.missing = set()
    again = Collector(collector.store, collector.client, refresh=True)
    pipeline.collect_selected(again, guard, found, proof, d98)
    d98.changed = {}
    assert pipeline.audit(collector.store, found, proof, d98)["body"]["status"] == "READY"
    collector.store.close()


def test_grade_hours_after_the_weekly_list_are_audited_too(tmp_path):
    _, collector, found, proof, d98 = coin_run(tmp_path)
    pipeline.collect_selected(collector, collector.client._transport, found, proof, d98)
    # D99 reads [W-31d, W+6d) here, so the hour before that range must not matter.
    d98.absent = {W - 31 * DAY - HOUR, W - 31 * DAY, W + 6 * DAY}
    report = pipeline.audit(collector.store, found, proof, d98)["body"]
    assert [(p["kind"], p["at"]) for p in report["problems"]] == [
        ("missing_d98_hour", W + 6 * DAY),  # also a whole five-minute hour without a reference
        ("missing_d98_hour", W - 31 * DAY),
    ]
    collector.store.close()


@pytest.mark.parametrize("code,refused", [(10001, True), (10006, False), (10016, False)])
def test_only_an_invalid_symbol_counts_as_a_refused_risk_table(code, refused):
    _, api = client(Exchange(TINY_COIN), TINY_COIN, {"SYNAUSDT"})
    body = encode({"retCode": code, "retMsg": "x"}).encode()
    api._transport.inner = type("T", (), {"get": lambda *_: (200, body)})()
    if refused:
        assert api.tiers("SYNAUSDT")["rows"] == []
    else:
        with pytest.raises(BybitApiError):
            api.tiers("SYNAUSDT")


def test_unavailable_history_stops_after_one_page(tmp_path):
    start = W - WEEK
    exchange, collector, found, proof, d98 = coin_run(tmp_path, {("kline", "SYNAUSDT", start)})
    with pytest.raises(InputError, match="does not reach"):
        pipeline.collect_selected(collector, collector.client._transport, found, proof, d98)
    assert len(exchange.calls) == 1
    collector.store.close()


def test_halts_extend_only_the_coin_preparation():
    contract = Contract(A, "SYNA")
    plain_week = signal_spans(TINY_COIN, contract, [(0, W)], evidence(TINY_COIN))
    assert plain_week == [(W - WEEK, W + WEEK)]
    # 120 whole hours remain with a 48-hour halt, 119 with one more hour halted.
    for hours, days in ((48, 7), (49, 8)):
        proof = evidence(TINY_COIN, halts=[row(start=W - hours * HOUR, end=W)])
        assert signal_spans(TINY_COIN, contract, [(0, W)], proof)[0][0] == W - days * DAY
    young = Contract(ContractId("SYNAUSDT", W - 3 * DAY + 1), "SYNA")
    first = signal_spans(TINY_COIN, young, [(0, W)], evidence(TINY_COIN))[0][0]
    assert first == W - 3 * DAY + HOUR
    first = signal_spans(TINY_STOCK, contract, [(0, W)], evidence(TINY_STOCK))[0][0]
    assert first == TINY_STOCK.segments[0].data[0]


def test_stock_bars_absent_before_the_first_trade_stop_nothing(tmp_path):
    launch, hour = W - 35 * DAY - 60_000, W - 35 * DAY

    def run(folder, traded):
        """The hourly bar exists from `hour`, five-minute bars only from the first trade."""
        exchange = Exchange(TINY_STOCK)
        exchange.trading = [stock("SYNAUSDT", launch)]
        exchange.edit = lambda tail, q, rows: [
            r for r in rows if q.get("interval") != "5" or tail != "kline" or int(r[0]) >= traded
        ]
        guard, api = client(exchange, TINY_STOCK)
        folder.mkdir()
        store = Store(folder / "d114-stock.sqlite", TINY_STOCK)
        taken = metadata.stock_bundle(api, guard, Clock())
        store.save_document("bundle", taken)
        proof = evidence(TINY_STOCK, digest(taken))
        found = pipeline.population(store, proof, exchange.trading)
        collector = Collector(store, api)
        pipeline.collect_hourly(collector, guard, found)
        assert names(pipeline.select(store, found, proof)["weeks"][0]) == ["SYNAUSDT"]
        try:
            pipeline.collect_selected(collector, guard, found, proof)
            return pipeline.audit(store, found, proof, snapshot=exchange.trading)["body"]
        finally:
            store.close()

    body = run(tmp_path / "head", hour + 7 * FIVE)
    assert (body["status"], body["problems"]) == ("READY", [])
    # Trading began in that hour, so a bar absent after it is still a lost one.
    with pytest.raises(InputError, match="does not reach"):
        run(tmp_path / "lost", hour + HOUR + FIVE)


def test_stock_pipeline_keeps_an_ended_contract_and_lists_its_substitutes(tmp_path):
    end = W + 3 * DAY
    exchange = Exchange(TINY_STOCK)
    exchange.trading = [stock("SYNAUSDT"), stock("SYNLOWUSDT")]
    exchange.closed = [stock("SYNGONEUSDT", OLD, "Closed", end) | {"lotSizeFilter": {}}]
    exchange.turnover["SYNLOWUSDT"] = "1"
    exchange.missing = {("mark-price-kline", "SYNGONEUSDT", W)}
    guard, api = client(exchange, TINY_STOCK)
    store = Store(tmp_path / "d114-stock.sqlite", TINY_STOCK)
    taken = metadata.stock_bundle(api, guard, Clock())
    store.save_document("bundle", taken)
    lots = ("qtyStep", "minOrderQty", "minNotionalValue", "maxMktOrderQty")
    absent = [
        {"symbol": "SYNGONEUSDT", "launch": OLD, "notice": "search log", "item": name}
        for name in (*lots, "mark")
    ]
    proof = evidence(TINY_STOCK, digest(taken), no_copies=absent)
    found = pipeline.population(store, proof, exchange.trading)
    collector = Collector(store, api)
    pipeline.collect_hourly(collector, guard, found)
    asked = {q["symbol"] for tail, q in exchange.calls if tail == "kline"}
    assert asked == {"SYNAUSDT", "SYNGONEUSDT", "SYNLOWUSDT"}
    week = pipeline.select(store, found, proof)["weeks"][0]
    assert names(week) == ["SYNAUSDT", "SYNGONEUSDT"]
    pipeline.collect_selected(collector, guard, found, proof)
    gone = ContractId("SYNGONEUSDT", OLD)
    assert store.times("trade5", gone, START, W + WEEK)[-1] == end - FIVE
    assert store.times("funding", gone, START, W + WEEK)[0] == W - 40 * DAY
    report = pipeline.audit(store, found, proof, snapshot=exchange.trading)["body"]
    assert (report["status"], report["problems"]) == ("READY", [])
    assert report["gate2_inputs"] == "READY"
    # Without the search record the same absences stay undecided.
    unsearched = evidence(TINY_STOCK, digest(taken))
    blocked = pipeline.audit(store, found, unsearched, snapshot=exchange.trading)["body"]
    assert (blocked["status"], blocked["gate2_inputs"]) == ("INPUT_UNDECIDED", "UNDECIDED")
    assert blocked["closed_stock_substitutes"] == []
    assert {s.get("item", s["kind"]) for s in report["closed_stock_substitutes"]} == {
        "missing_mark",
        *lots,
    }
    store.close()
    assert [p.name for p in tmp_path.iterdir()] == ["d114-stock.sqlite"]


@pytest.mark.parametrize("newest_first", [True, False])
def test_a_risk_table_belongs_to_the_latest_closed_round_only(tmp_path, newest_first):
    old, new = ContractId("SYNAUSDT", OLD), ContractId("SYNAUSDT", W + 4 * DAY)
    rounds = [
        stock("SYNAUSDT", OLD, "Closed", W + 3 * DAY),
        stock("SYNAUSDT", new.launch, "Closed", W + 6 * DAY),
    ]
    exchange = Exchange(TINY_STOCK)
    exchange.closed = rounds[::-1] if newest_first else rounds
    guard, api = client(exchange, TINY_STOCK)
    store = Store(tmp_path / "d114-stock.sqlite", TINY_STOCK)
    taken = metadata.stock_bundle(api, guard, Clock())
    assert sum(tail == "risk-limit" for tail, _ in exchange.calls) == 1
    answers = {r["launch"]: (len(r["rows"]), r["refused"]) for r in taken["tiers"]}
    assert answers == {OLD: (0, "symbol names a later round"), new.launch: (1, None)}
    store.save_document("bundle", taken)
    proof = evidence(TINY_STOCK, digest(taken))
    found = pipeline.population(store, proof, [])
    collector = Collector(store, api)
    pipeline.collect_hourly(collector, guard, found)
    pipeline.select(store, found, proof)
    pipeline.collect_selected(collector, guard, found, proof)
    entry = {"contract": old.text(), "item": "risk_tiers"}
    report = pipeline.audit(store, found, proof, snapshot=[])["body"]
    assert (report["status"], report["gate2_inputs"]) == ("READY", "UNDECIDED")
    assert report["gate2_problems"] == [{"kind": "unproven_absence", **entry}]
    searched = evidence(
        TINY_STOCK,
        digest(taken),
        no_copies=[{"symbol": old.symbol, "launch": OLD, "notice": "log", "item": "risk_tiers"}],
    )
    report = pipeline.audit(store, found, searched, snapshot=[])["body"]
    assert (report["status"], report["gate2_inputs"]) == ("READY", "READY")
    assert report["closed_stock_substitutes"] == [{"kind": "missing_spec", **entry}]
    store.close()


def test_rounds_known_only_from_notices_are_ordered_by_listing_time():
    listed, table_ = ContractId("SYNAUSDT", W), {"rows": [{}], "refused": None}
    saved = {"tiers": [{"symbol": "SYNAUSDT", "launch": W, **table_}]}
    earlier, later = ContractId("SYNAUSDT", OLD), ContractId("SYNAUSDT", W + DAY)
    found = metadata.risk_tables(saved, [earlier, listed])
    assert found[earlier] == metadata.LATER_ROUND and found[listed]["rows"] == [{}]
    # The listed round is not the latest one, so the symbol's answer is not proven to be its own.
    found = metadata.risk_tables(saved, [listed, later])
    assert found == {listed: metadata.LATER_ROUND, later: None}


def test_stock_list_change_around_f_stops():
    exchange = Exchange(TINY_STOCK)
    exchange.trading = [stock("SYNAUSDT")]
    guard, api = client(exchange, TINY_STOCK)

    def edit(tail, q, rows):
        asked = sum(c[1].get("status") == "Closed" for c in exchange.calls)
        late = q.get("status") == "Closed" and asked == 2
        return [stock("SYNNEWUSDT", OLD, "Closed", W)] if late else rows

    exchange.edit = edit
    with pytest.raises(InputError, match="around F"):
        metadata.stock_bundle(api, guard, Clock())


def times_from(gaps):
    result = [W]
    for gap in gaps:
        result.append(result[-1] + gap * HOUR)
    return result


def settled(times, relevant, proof=None):
    proof = proof or evidence()
    changes = window_changes(proof.funding_changes.get(A, []), COIN.segments, 0)
    return check_settlements(times, A, proof, changes, relevant)


def change(effective, interval, first):
    return row(published=W - DAY, effective=effective, interval=interval * HOUR, first=first)


def offsets(found):
    return [(p["kind"], (p["at"] - W) // HOUR) for p in found]


@pytest.mark.parametrize(
    "gaps,problems,notes",
    [
        ([8, 8, 8], 0, 0),
        ([8, 8, 4, 4], 0, 1),  # accepted as an estimate, and listed as one
        ([1, 3, 4, 4], 1, 1),  # the first gap has no earlier neighbour to prove it
        ([1, 1, 1, 1, 1, 3, 4, 4], 0, 1),  # hourly to four-hourly, landing on the new grid
        ([4, 4, 8, 4, 4], 1, 0),  # one settlement absent
        ([1, 1, 2, 1, 1], 1, 0),
        ([8, 8, 16, 8, 8], 1, 0),
        ([8, 8, 16, 16, 8, 8], 2, 0),  # never longer than eight hours without a notice
        ([1, 1, 5, 4, 4], 1, 0),  # longer than both neighbours
        ([1, 1, 2, 8, 8], 1, 0),  # next settlement is off the new grid
        ([4, 4, 8], 1, 0),  # the last gap cannot prove a new interval
    ],
)
def test_neighbour_estimate_without_a_notice(gaps, problems, notes):
    times = times_from(gaps)
    found, noted = settled(times, [(W, times[-1] + 1)])
    assert (len(found), len(noted)) == (problems, notes)
    assert settled(times, [(times[-1] + 3 * DAY, times[-1] + 4 * DAY)])[0][0]["kind"] != (
        "funding_gap"
    )


def test_announced_interval_finds_two_missing_settlements_the_estimate_would_accept():
    times = [W + h * HOUR for h in (0, 1, 2, 4, 6, 7, 8)]
    span = [(W, W + 9 * HOUR)]
    assert settled(times, span)[0] == []
    proof = evidence(funding_changes=[change(W, 1, W)])
    assert offsets(settled(times, span, proof)[0]) == [
        ("funding_missing", 3),
        ("funding_missing", 5),
    ]


@pytest.mark.parametrize("announced", [True, False])
def test_missing_first_and_last_settlements_are_found(announced):
    proof = evidence(funding_changes=[change(W - 2 * DAY, 1, W - 2 * DAY)] if announced else [])
    full = [W + h * HOUR for h in range(-48, 24)]
    span = [(W, W + DAY)]
    assert settled(full, span, proof) == ([], [])
    tail = settled(full[:-1], span, proof)[0]
    head = settled([t for t in full if t != W], span, proof)[0]
    if announced:
        assert (offsets(tail), offsets(head)) == (
            [("funding_missing", 23)],
            [("funding_missing", 0)],
        )
    else:
        assert (offsets(tail), offsets(head)) == ([("funding_tail", 22)], [("funding_gap", -1)])
    # Nothing at or before the start leaves the first settlement unproven.
    assert settled([t for t in full if t > W], span)[0][0]["kind"] == "funding_head"


@pytest.mark.parametrize("announced", [True, False])
def test_a_short_halt_never_excuses_a_long_gap(announced):
    full = [W + h * HOUR for h in range(-48, 24)]
    times = [t for t in full if not W + 5 * HOUR <= t < W + 9 * HOUR]
    changes = [change(W - 2 * DAY, 1, W - 2 * DAY)] if announced else []
    for end, missing in ((9, 0), (6, 3)):
        halts = [row(start=W + 5 * HOUR, end=W + end * HOUR)]
        proof = evidence(funding_changes=changes, halts=halts)
        found, noted = settled(times, [(W, W + DAY)], proof)
        if announced:
            assert (len(found), len(noted)) == (missing, 4 - missing)
        else:
            assert offsets(found) == ([("funding_gap", 4)] if missing else [])


def test_announced_change_is_checked_on_both_sides():
    span = [(W, W + DAY)]
    before = [W + h * HOUR for h in range(-48, 9, 8)]
    proof = evidence(funding_changes=[change(W + 8 * HOUR, 4, W + 12 * HOUR)])
    good = before + [W + h * HOUR for h in (12, 16, 20)]
    assert settled(good, span, proof) == ([], [])
    # The old settlement at the effective time, the announced first one and the last one.
    for hour, kind in ((8, "funding_tail"), (12, "funding_missing"), (20, "funding_missing")):
        found = settled([t for t in good if t != W + hour * HOUR], span, proof)[0]
        assert found[0]["kind"] == kind
    # A settlement the notice rules out contradicts it, and so does an unannounced return.
    extra = settled(sorted([*good, W + 13 * HOUR]), span, proof)[0]
    assert offsets(extra) == [("funding_unexpected", 13)]
    back = evidence(
        funding_changes=[
            change(W + 8 * HOUR, 4, W + 12 * HOUR),
            change(W + 16 * HOUR, 1, W + 17 * HOUR),
        ]
    )
    hourly_end = before + [W + h * HOUR for h in (12, 16, *range(17, 24))]
    assert settled(hourly_end, span, back) == ([], [])
    assert settled(hourly_end, span, proof)[0]
    # A notice whose first settlement comes too late leaves a hole of its own.
    late = evidence(funding_changes=[change(W + 8 * HOUR, 1, W + 20 * HOUR)])
    times = before + [W + h * HOUR for h in range(20, 24)]
    assert offsets(settled(times, span, late)[0]) == [("funding_gap", 8)]


def test_a_notice_before_the_seal_is_not_carried_over_it():
    early = row(published=0, effective=SEAL[0] - DAY, interval=HOUR, first=SEAL[0] - DAY)
    late = row(published=SEAL[1], effective=SEAL[1] + DAY, interval=HOUR, first=SEAL[1] + DAY)
    known = evidence(STOCK, funding_changes=[early, late]).funding_changes[A]
    assert window_changes(known, STOCK.segments, 0) == known[:1]
    assert window_changes(known, STOCK.segments, 1) == known[1:]


def audited_funding(times, spans, changes):
    """Both steps the audit runs for the first stock window."""
    proof = evidence(STOCK, funding_changes=changes)
    known = window_changes(proof.funding_changes.get(A, []), STOCK.segments, 0)
    return check_settlements(times, A, proof, known, spans)


@pytest.mark.parametrize("step", [8, 4])  # complete, and with every other settlement missing late
def test_a_notice_after_the_checked_span_changes_nothing(step):
    seal = SEAL[0]
    after_seal = row(published=SEAL[1], effective=SEAL[1] + DAY, interval=HOUR, first=SEAL[1] + DAY)
    times = list(range(seal - 8 * DAY, seal, 8 * HOUR))
    if step == 4:
        times = sorted({*times, *range(seal - 8 * DAY, seal - 2 * DAY, 4 * HOUR)})
        times.remove(seal - 5 * DAY)
    spans = [(seal - 7 * DAY, seal)]
    plain_result = audited_funding(times, spans, [])
    assert (plain_result == ([], [])) == (step == 8)
    assert audited_funding(times, spans, [after_seal]) == plain_result
    # Same window, but after the last selected week, whether or not later data was collected.
    end = seal - 4 * DAY
    for known in (times, [t for t in times if t < end]):
        expected = audited_funding(known, [(seal - 7 * DAY, end)], [])
        for effective in (end, end + DAY):
            later = row(published=W, effective=effective, interval=HOUR, first=effective)
            found = audited_funding(known, [(seal - 7 * DAY, end)], [later])
            assert found == expected


def test_a_notice_between_two_selected_weeks_leaves_the_first_one_alone():
    start = SEAL[0] - 28 * DAY
    middle = start + 10 * DAY
    old = list(range(start - 2 * DAY, middle, 8 * HOUR))
    new = list(range(middle, start + 21 * DAY, HOUR))
    spans = [(start, start + 7 * DAY), (start + 14 * DAY, start + 21 * DAY)]
    changed = row(published=W, effective=middle, interval=HOUR, first=middle)
    assert audited_funding(old + new, spans, [changed]) == ([], [])
    # A hole in the first week is found with or without the notice, and exactly once.
    hole = [t for t in old if t != start + 3 * DAY] + new
    for changes in ([], [changed]):
        found = audited_funding(hole, spans, changes)[0]
        assert [(p["kind"], p["at"]) for p in found] == [
            ("funding_gap", start + 71 * HOUR - 7 * HOUR)
        ]
    # A hole in the second week is still judged by the notice.
    late = [t for t in old + new if t != start + 15 * DAY]
    found = audited_funding(late, spans, [changed])[0]
    assert [(p["kind"], p["at"]) for p in found] == [("funding_missing", start + 15 * DAY)]


def test_a_notice_effective_before_the_span_still_rules_it():
    start = SEAL[0] - 14 * DAY
    early = row(published=W, effective=start - 9 * DAY, interval=HOUR, first=start - 9 * DAY)
    times = [t for t in range(start - 9 * DAY, SEAL[0], HOUR) if t % (2 * HOUR) == 0]
    spans = [(start, start + 7 * DAY)]
    assert audited_funding(times, spans, []) == ([], [])
    assert {p["kind"] for p in audited_funding(times, spans, [early])[0]} == {"funding_missing"}


def test_a_change_whose_first_settlement_falls_after_the_span_is_compared_up_to_its_end():
    end = SEAL[0] - DAY
    spans = [(end - 7 * DAY, end)]
    times = list(range(end - 8 * DAY, end, 8 * HOUR))
    for effective, problems in ((end - 8 * HOUR, 0), (end - 32 * HOUR, 1)):
        changed = row(published=W, effective=effective, interval=8 * HOUR, first=end + 4 * HOUR)
        known = [t for t in times if t <= effective]
        found = audited_funding(known, spans, [changed])[0]
        assert len(found) == problems
        assert all(p["end"] == end for p in found)


E = 1_786_924_800_000  # 2026-08-17 00:00 UTC, the end of the first selected week


def test_a_settlement_after_a_selected_week_never_changes_its_verdict():
    first, second = (E - 7 * DAY, E), (E + 7 * DAY, E + 14 * DAY)
    full = list(range(E - 8 * DAY, E + 14 * DAY, 8 * HOUR))
    # Only the first settlement of the unselected week is absent: outside both weeks.
    hole = [t for t in full if t != E]
    for times in (full, hole, [t for t in hole if t < E]):
        assert audited_funding(times, [first], []) == ([], [])
    for times in (full, hole):
        assert audited_funding(times, [second], []) == ([], [])
        assert audited_funding(times, [first, second], []) == ([], [])


@pytest.mark.parametrize(
    "absent,kind,at",
    [
        (E - 8 * HOUR, "funding_tail", E - 16 * HOUR),  # the last one of the first week
        (E - 7 * DAY, "funding_gap", E - 7 * DAY - 8 * HOUR),  # the first one, by its history
        (E + 7 * DAY - 8 * HOUR, "funding_gap", E + 7 * DAY - 16 * HOUR),  # the day before
        (E + 14 * DAY - 8 * HOUR, "funding_tail", E + 14 * DAY - 16 * HOUR),
    ],
)
def test_a_settlement_absent_from_a_selected_week_still_blocks_it(absent, kind, at):
    spans = [(E - 7 * DAY, E), (E + 7 * DAY, E + 14 * DAY)]
    times = [t for t in range(E - 8 * DAY, E + 14 * DAY, 8 * HOUR) if t != absent]
    found = audited_funding(times, spans, [])[0]
    assert [(p["kind"], p["at"]) for p in found] == [(kind, at)]


def test_later_settlements_are_invisible_whatever_they_are():
    source = random.Random(114)
    span = (E - 7 * DAY, E)
    for _ in range(500):
        step = source.choice([1, 4, 8]) * HOUR
        times = [t for t in range(E - 8 * DAY, E, step) if source.random() > 0.02]
        later = sorted(source.sample(range(E, E + 7 * DAY, HOUR), source.randrange(1, 40)))
        changed = row(published=W, effective=E - 2 * DAY, interval=step, first=E - 2 * DAY)
        for changes in ([], [changed]):
            alone = audited_funding(times, [span], changes)
            assert audited_funding(times + later, [span], changes) == alone


@pytest.mark.parametrize(
    "old,new,effective,first",
    [
        (8, 4, E - 8 * HOUR, E - 4 * HOUR),
        (4, 8, E - 8 * HOUR, E),
        (4, 8, E - 16 * HOUR, E - 8 * HOUR),
    ],
)
def test_a_change_at_the_very_end_of_a_week_needs_its_notice(old, new, effective, first):
    times = [
        *range(E - 8 * DAY, effective + 1, old * HOUR),
        *range(first, E + 7 * DAY, new * HOUR),
    ]
    spans = [(E - 7 * DAY, E)]
    # One new interval inside the week proves nothing, and the following week is not evidence.
    assert audited_funding(times, spans, [])[0]
    changed = row(published=W, effective=effective, interval=new * HOUR, first=first)
    assert audited_funding(times, spans, [changed]) == ([], [])


# --- closed stock substitutes ----------------------------------------------------------------

TIERS = {"rows": [{"riskLimitValue": "1", "maintenanceMargin": "0.01", "maxLeverage": "5"}]}


def checked_items(live, tiers=TIERS, copy=None, searched=(), delist=W):
    found = Findings()
    proof = evidence(STOCK, no_copies=[row(item=name) for name in searched])
    check_items(Contract(A, "a", delist), item_states(live, tiers), copy, proof, found)
    return {
        name: [(p["kind"], p["item"]) for p in getattr(found, name)]
        for name in ("problems", "gate2", "substitutes", "preserved")
        if getattr(found, name)
    }


def lot(**values):
    full = stock("SYNAUSDT", status="Closed", end=W)
    return full | {"lotSizeFilter": full["lotSizeFilter"] | values}


@pytest.mark.parametrize("bad", ["abc", "-0.1", "0", "NaN"])
def test_a_broken_specification_value_is_never_absence(bad):
    broken = {"problems": [("invalid_spec", "qtyStep")]}
    assert checked_items(lot(qtyStep=bad), copy=lot(), searched=["qtyStep"]) == broken
    assert checked_items(lot(qtyStep=bad), delist=None) == broken
    tiers = {"rows": [{**TIERS["rows"][0], "maintenanceMargin": bad}]}
    assert checked_items(lot(), tiers, searched=["risk_tiers"]) == {
        "problems": [("invalid_spec", "risk_tiers")]
    }


@pytest.mark.parametrize("empty", [None, ""])
def test_absence_needs_the_answer_and_every_copy(empty):
    live = lot(qtyStep=empty)
    item_ = ("missing_spec", "qtyStep")
    assert checked_items(lot()) == {}
    assert checked_items(live, copy=lot()) == {"preserved": [("preserved_spec", "qtyStep")]}
    assert checked_items(live) == {"gate2": [("unproven_absence", "qtyStep")]}
    assert checked_items(live, copy=live) == {"gate2": [("unproven_absence", "qtyStep")]}
    assert checked_items(live, copy=live, searched=["qtyStep"]) == {"substitutes": [item_]}
    conflict = {"problems": [("copy_conflict", "qtyStep")]}
    assert checked_items(live, copy=lot(qtyStep="abc"), searched=["qtyStep"]) == conflict
    assert checked_items(live, copy=lot(), searched=["qtyStep"]) == conflict
    # A contract still trading at the freeze never gets a copy or a substitute.
    assert checked_items(live, copy=lot(), delist=None) == {"gate2": [item_]}
    no_tick = lot() | {"priceFilter": {}}
    assert checked_items(no_tick) == {"problems": [("unproven_absence", "tickSize")]}


def test_risk_table_absence_needs_a_normal_or_refused_answer():
    substitute = {"substitutes": [("missing_spec", "risk_tiers")]}
    for tiers in ({"rows": []}, {"rows": [{**TIERS["rows"][0], "maxLeverage": ""}]}):
        assert checked_items(lot(), tiers, searched=["risk_tiers"]) == substitute
    unproven = {"gate2": [("unproven_absence", "risk_tiers")]}
    assert checked_items(lot(), None, searched=["risk_tiers"]) == unproven
    assert checked_items(lot(), {"rows": []}) == unproven


def mark_run(tmp_path, *, mark="100", trade="100", closed=True, page=True, searched=True):
    store = Store(tmp_path / "d114-stock.sqlite", TINY_STOCK)
    if mark is not None:
        store.put("mark5", A, [[str(W), mark]], "m", {})
    if trade is not None:
        store.put("trade5", A, [[str(W), trade, trade, trade, trade, "1", "1"]], "t", {})
    halts = [row(start=W, end=W + FIVE)]
    copies = [row(item="mark")] if searched else []
    proof = evidence(TINY_STOCK, halts=halts, no_copies=copies)
    contract, found = Contract(A, "a", W + DAY if closed else None), Findings()
    check_marks(store, contract, [W], [(W, W)] if page else [], proof, closed, found)
    store.close()
    return [p["kind"] for p in found.problems], [p["kind"] for p in found.substitutes]


@pytest.mark.parametrize(
    "case,problems,substitutes",
    [
        ({}, [], []),
        ({"mark": "0"}, ["invalid_mark"], []),
        ({"mark": "0", "closed": False}, ["invalid_mark"], []),
        ({"mark": "-1"}, ["invalid_mark"], []),
        ({"mark": None}, [], ["missing_mark"]),
        ({"mark": None, "closed": False}, ["missing_mark"], []),
        ({"mark": None, "trade": None}, ["missing_mark_substitute"], []),  # an announced halt too
        ({"mark": None, "trade": "0"}, ["missing_mark_substitute"], []),
        ({"mark": None, "page": False}, ["missing_mark"], []),  # never asked is not absent
        ({"mark": None, "searched": False}, ["unproven_absence"], []),
    ],
)
def test_settlement_mark_or_its_proven_substitute(tmp_path, case, problems, substitutes):
    assert mark_run(tmp_path, **case) == (problems, substitutes)


# --- storage and D98 identity ----------------------------------------------------------------


def test_no_local_read_or_write_touches_the_seal(tmp_path):
    store = Store(tmp_path / "d114-stock.sqlite", STOCK)
    start, end = SEAL
    for first, last in (
        (start - DAY, end + DAY),
        (start - 1, start + 1),
        (start, end),
        (end - 1, end),
    ):
        for read in (store.times, lambda *a: list(store.rows(*a))):
            with pytest.raises(ValueError, match="allowed windows"):
                read("funding", A, first, last)
    with pytest.raises(ValueError, match="allowed windows"):
        store.put("funding", A, [[str(start - 1), "0"], [str(start), "0"]], "p", {})
    assert store.times("funding", A, start - DAY, start) == []
    store.close()


def test_stock_steps_ask_the_store_window_by_window():
    calls = []

    class Recorder:
        market = STOCK

        def document(self, key):
            listed = [{"symbol": A.symbol, "launch": contract.id.launch}]
            weeks = [(0, epoch("2026-05-25")), (1, epoch("2026-12-14"))]
            return {"weeks": [{"segment": i, "week": w, "selected": listed} for i, w in weeks]}

        def times(self, series, contract, start, end):
            calls.append((series, start, end))
            return list(range(start, end, FIVE)) if series == "trade5" else []

        def rows(self, series, contract, start, end):
            calls.append((series, start, end))
            return iter(())

        def pages(self):
            return iter(())

        def page(self, key):
            return {"rows": 0}

        def data_hash(self):
            return ""

    contract = Contract(ContractId(A.symbol, epoch("2026-04-22")), "a")
    store = Recorder()
    exchange = Exchange(STOCK)
    guard, api = client(exchange, STOCK)
    found = {contract.id: contract}
    pipeline.collect_selected(Collector(store, api), guard, found, evidence(STOCK))
    audit_inputs(
        STOCK,
        store,
        found,
        pipeline.selection(store),
        evidence(STOCK),
        pipeline.settlement_times(STOCK, store, None),
        {contract.id: (None, None)},
        {},
        None,
    )
    assert exchange.calls == [] and {c[0] for c in calls} >= {"funding", "trade5", "trade60"}
    assert all(STOCK.segment_of(start, end) for _, start, end in calls)
    funding = {c[1:] for c in calls if c[0] == "funding"}
    assert {segment.data for segment in STOCK.segments} <= funding


def test_store_refuses_other_files_and_changed_rows(tmp_path):
    for name in ("d98-design.sqlite", "d114-stock.sqlite"):
        with pytest.raises(ValueError):
            Store(tmp_path / name, TINY_COIN)
    store = Store(tmp_path / "d114-coin.sqlite", TINY_COIN)
    values = list(hour_candle(W))
    store.put("trade5", A, [values], "p", {})
    store.put("trade5", A, [[values[0], "100.00", *values[2:]]], "p", {})
    with pytest.raises(InputError, match="conflicting"):
        store.put("trade5", A, [[values[0], "100.01", *values[2:]]], "p", {})
    with pytest.raises(InputError):
        store.put("trade5", A, [[str(W + FIVE), "NaN", *values[2:]]], "p", {})
    assert store.times("trade5", A, START, W + WEEK) == [W]
    store.close()
    texts = ("1.50", "10", "0.000", "-0.0", "1E-7")
    assert [plain(t) for t in texts] == ["1.5", "10", "0", "0", "0.0000001"]


def test_d98_is_readable_only_after_its_registered_identity_matches(tmp_path):
    path = tmp_path / "source.sqlite"
    source, published = dataset(path)
    writer = D98Store(path)
    writer.freeze("registered")
    writer.close()
    known = {
        "freeze": "registered",
        "pool_digest": source["sha256"],
        "data_hash": published["body"]["data_hash"],
    }
    with verified_d98(source, published, path, **known) as d98:
        found = d98.turnover(ContractId("SYNUSDT", 0), 0, epoch("2021-11-02"))
        assert len(found) == 24
    for wrong in ({"freeze": "x"}, {"pool_digest": "x"}, {"data_hash": "x"}):
        with pytest.raises(ValueError):
            with verified_d98(source, published, path, **(known | wrong)):
                pytest.fail("unregistered data must never be readable")
    # Same file name and freeze mark, one changed value: the recomputed hash refuses it.
    db = sqlite3.connect(path)
    db.execute("UPDATE bars_1h SET turnover='1' WHERE start=(SELECT min(start) FROM bars_1h)")
    db.commit()
    db.close()
    with pytest.raises(ValueError, match="data_hash"):
        with verified_d98(source, published, path, **known):
            pytest.fail("changed data must never be readable")


def test_command_refuses_unmerged_or_foreign_code(monkeypatch):
    spec = importlib.util.spec_from_file_location("d114_tool", ROOT / "tools/d114_collect.py")
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    package = type("P", (), {"__file__": str(ROOT / "src/richletsgo/__init__.py")})
    monkeypatch.setattr(tool, "richletsgo", package)

    class Git:
        @staticmethod
        def check_output(command, **_):
            return "" if "status" in command else "head\n"

        @staticmethod
        def run(*_, **__):
            return type("R", (), {"returncode": 1})()

    monkeypatch.setattr(tool, "subprocess", Git)
    with pytest.raises(SystemExit, match="not merged"):
        tool.require_merged(ROOT)
    package.__file__ = str(ROOT / "elsewhere/__init__.py")
    with pytest.raises(SystemExit, match="not from this checkout"):
        tool.require_merged(ROOT)


# --- intervals changed by the exchange without notices ---------------------------------------


def automatic(gaps, auto, *changes, last=1):
    times = times_from([8, *gaps])  # one more old settlement, so the old interval is proven
    proof = evidence(funding_changes=list(changes))
    known = window_changes(proof.funding_changes[A], COIN.segments, 0)
    span = (W, times[-1] + last * HOUR)
    return check_settlements(times, A, proof, known, [span], auto)


def test_a_notice_ends_where_automatic_intervals_begin():
    notice = change(W + 16 * HOUR, 4, W + 20 * HOUR)
    gaps = [8, 4, 4, 4, 4, 1, 1, 1, 1]
    ruled, _ = automatic(gaps, (0, 0), notice)
    assert {k for k, _ in offsets(ruled)} == {"funding_unexpected"}
    # Automatic from hour 28: the later hourly settlements are estimated and listed.
    assert automatic(gaps, (W + 28 * HOUR, W + 9 * DAY), notice)[0] == []
    # Before that moment the notice still rules exactly.
    found, _ = automatic([8, 4, 8, 4, 4], (W + 32 * HOUR, W + 9 * DAY), notice)
    assert ("funding_missing", 24) in offsets(found)


def test_a_notice_inside_the_automatic_period_proves_two_settlements():
    auto = (W, W + 9 * DAY)
    notice = change(W + 16 * HOUR, 4, W + 20 * HOUR)
    assert automatic([8, 4, 4, 1, 1, 1], auto, notice)[0] == []
    found, _ = automatic([8, 8, 4, 4], auto, notice)
    assert ("funding_missing", 20) in offsets(found)
    found, _ = automatic([8, 4, 8, 4, 4], auto, notice)
    assert ("funding_missing", 24) in offsets(found)
    # A real gap afterwards is still an error, and so is a lost end.
    assert offsets(automatic([8, 4, 4, 4, 8, 4, 4], auto, notice)[0]) == [("funding_gap", 28)]
    assert offsets(automatic([8, 4, 4, 4], auto, notice, last=9)[0]) == [("funding_tail", 28)]


def test_a_notice_at_the_end_of_the_automatic_period_rules_again():
    auto = (W, W + 32 * HOUR)
    inside = change(W + 16 * HOUR, 4, W + 20 * HOUR)
    fixed = change(W + 32 * HOUR, 8, W + 40 * HOUR)
    assert automatic([8, 4, 4, 4, 4, 8, 8, 8], auto, inside, fixed)[0] == []
    found, _ = automatic([8, 4, 4, 4, 4, 8, 8, 4, 4], auto, inside, fixed)
    assert offsets(found) == [("funding_unexpected", 52)]
    assert COIN.auto[0] == epoch("2025-10-30T08:00") and STOCK.auto[1] == epoch("2026-08-07T16:00")
