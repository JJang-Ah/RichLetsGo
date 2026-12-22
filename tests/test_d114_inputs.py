"""D114 PR 1: frozen boundaries, guards, metadata bundle, weekly lists, collection, audit."""

import importlib.util
import sqlite3
from decimal import Decimal
from pathlib import Path

import pytest
from d98_fixtures import dataset
from d114_fixtures import (
    OLD,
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
from richletsgo.research.d114.audit import funding_gaps, spec_gaps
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
    STOCK,
    WEEK,
    InputError,
    common_hash,
    epoch,
    verify_rules,
)
from richletsgo.research.d114.selection import weekly_lists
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
    assert store.times("trade5", A, 0, W + WEEK) == []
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


# --- metadata bundle -------------------------------------------------------------------------


class Clock:
    def __init__(self, step=1):
        self.now, self.step = epoch("2027-01-01"), step

    def __call__(self):
        self.now += self.step
        return self.now


def coin_setup(*rows, closed=()):
    exchange = Exchange(TINY_COIN)
    exchange.trading, exchange.closed = list(rows), list(closed)
    source = pool(
        ("SYNAUSDT", OLD, "SYNA", None),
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
    assert store.times("mark5", A, 0, W + WEEK) == list(range(W, W + WEEK, 8 * HOUR))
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
    proof = evidence(TINY_STOCK, digest(taken))
    found = pipeline.population(store, proof, exchange.trading)
    collector = Collector(store, api)
    pipeline.collect_hourly(collector, guard, found)
    asked = {q["symbol"] for tail, q in exchange.calls if tail == "kline"}
    assert asked == {"SYNAUSDT", "SYNGONEUSDT", "SYNLOWUSDT"}
    week = pipeline.select(store, found, proof)["weeks"][0]
    assert names(week) == ["SYNAUSDT", "SYNGONEUSDT"]
    pipeline.collect_selected(collector, guard, found, proof)
    gone = ContractId("SYNGONEUSDT", OLD)
    assert store.times("trade5", gone, 0, W + WEEK)[-1] == end - FIVE
    assert store.times("funding", gone, 0, W + WEEK)[0] == W - 40 * DAY
    report = pipeline.audit(store, found, proof)["body"]
    assert (report["status"], report["problems"]) == ("READY", [])
    assert {s.get("field", s["kind"]) for s in report["closed_stock_substitutes"]} == {
        "missing_mark",
        "qtyStep",
        "minOrderQty",
        "minNotionalValue",
        "maxMktOrderQty",
    }
    store.close()
    assert [p.name for p in tmp_path.iterdir()] == ["d114-stock.sqlite"]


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


@pytest.mark.parametrize(
    "gaps,problems,transitions",
    [
        ([8, 8, 8], 0, 0),
        ([8, 8, 4, 4], 0, 0),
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
def test_funding_gap_rule(gaps, problems, transitions):
    times = times_from(gaps)
    found, changed = funding_gaps(times, A, evidence(), [(W, times[-1] + 1)])
    assert (len(found), len(changed)) == (problems, transitions)


def test_announced_interval_change_explains_a_gap_and_far_gaps_do_not_matter():
    times = times_from([4, 4, 8, 4, 4])
    change = row(published=W, effective=times[2] + 1, interval=8 * HOUR, first=times[3])
    proof = evidence(funding_changes=[change])
    found, changed = funding_gaps(times, A, proof, [(W, times[-1])])
    assert found == [] and [c["announced"] for c in changed] == [True]
    later = [(times[-1] + 3 * DAY, times[-1] + 4 * DAY)]
    assert funding_gaps(times, A, evidence(), later) == ([], [])


def test_specification_gaps_block_the_right_verdict():
    full = item("SYNAUSDT")
    tiers = {"rows": [{"riskLimitValue": "1", "maintenanceMargin": "0.01", "maxLeverage": "5"}]}
    assert spec_gaps(full, tiers) == {}
    assert spec_gaps(full | {"priceFilter": {}}, tiers) == {"tickSize": "market"}
    assert spec_gaps(full, {"rows": [], "refused": "x"}) == {"risk_tiers": "gate2"}
    blank = {"rows": [{**tiers["rows"][0], "maxLeverage": ""}]}
    assert spec_gaps(full, blank) == {"risk_tiers": "gate2"}


# --- storage and D98 identity ----------------------------------------------------------------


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
    assert store.times("trade5", A, 0, W + WEEK) == [W]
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
