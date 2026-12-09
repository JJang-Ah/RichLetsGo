import csv
import json
from datetime import date, timedelta
from decimal import Decimal as D

import pytest

from richletsgo.research.d109_index import (
    END,
    INITIAL,
    START,
    SYMBOLS,
    Bar,
    Indicators,
    Ledger,
    Position,
    Signal,
    Terms,
    gates,
    read_csv,
    study,
    summary,
)

DAY = date(2014, 12, 31)
TERMS = dict.fromkeys(SYMBOLS, Terms(D(".01"), D(".01")))
FLAT = Signal(False, False, D(1))
BUY = Signal(True, False, D(".01"))


def candle(open_=100, high=101, low=99, close=100):
    return Bar(*(D(str(v)) for v in (open_, high, low, close)))


def step(book, day=DAY, following=None, spy=None, spy_sig=FLAT, qqq_sig=FLAT):
    book.session(
        day, following, {"SPY": spy or candle(), "QQQ": candle()}, {"SPY": spy_sig, "QQQ": qqq_sig}
    )


def test_sizes_not_dependent_on_next_candle_or_mapping_order():
    prices = dict.fromkeys(SYMBOLS, D(100))
    signals = dict.fromkeys(SYMBOLS, BUY)
    book = Ledger(TERMS, True)
    book.reserve(prices, signals, INITIAL)
    assert book.entries == dict.fromkeys(SYMBOLS, (D(150), D(".03")))
    book.reserve(dict(reversed(prices.items())), dict(reversed(signals.items())), INITIAL)
    assert all(q == 150 for q, _ in book.entries.values())
    book.entries.clear()
    book.pos["SPY"] = Position(D(180), D(10), D(18000), DAY)
    book.reserve(prices, signals, INITIAL)
    assert book.entries == {"QQQ": (120, D(".03"))}
    book.exits["SPY"] = "signal"
    book.reserve(prices, signals, INITIAL)
    assert book.entries["QQQ"][0] == 150


@pytest.mark.parametrize(
    ("sig", "step_size", "expected"),
    [(Signal(True, False, D(0)), 1, "atr_zero"), (BUY, 200, "below_minimum")],
)
def test_skips(sig, step_size, expected):
    book = Ledger(dict.fromkeys(SYMBOLS, Terms(D(step_size), D(step_size))), True)
    book.reserve(dict.fromkeys(SYMBOLS, D(100)), {"SPY": sig, "QQQ": FLAT}, INITIAL)
    assert not book.entries and book.skipped[expected] == 1


@pytest.mark.parametrize(
    ("reserved", "o", "expected", "base"),
    [(True, 100, "signal", 100), (False, 90, "gap_stop", 90), (False, 100, "intraday_stop", 98)],
)
def test_exit_order_and_costs(reserved, o, expected, base):
    book = Ledger(TERMS, True)
    paid = book.fill(D(1), D(100), True)
    book.cash -= paid
    book.pos["SPY"] = Position(D(1), D(98), paid, DAY)
    if reserved:
        book.exits["SPY"] = "signal"
    step(book, DAY, DAY + timedelta(days=1), candle(o, 101, 89, 100), BUY)
    (tr,) = book.trades
    assert tr.reason == expected and "SPY" in book.entries
    proceeds = D(base) * D(".999") * (1 - D(".00055"))
    assert tr.pnl == proceeds - D(100) * D("1.001") * (1 + D(".00055"))
    assert book.cash == INITIAL + tr.pnl and book.charges["funding"] == 0


def test_intraday_stop_on_entry_and_resignal():
    book = Ledger(TERMS, True)
    book.entries["SPY"] = (D(1), D(2))
    step(book, DAY, DAY + timedelta(days=1), candle(low=97), BUY)
    assert book.trades[0].reason == "intraday_stop"
    assert "SPY" in book.entries and not book.charges["funding"]


@pytest.mark.parametrize("span", [1, 3, 4])
def test_funding_and_exit_day_count(span):
    book = Ledger(TERMS, True)
    book.entries["SPY"] = (D(2), D(5))
    step(book, DAY, DAY + timedelta(days=span))
    assert book.charges["funding"] == D(".0003") * span * 200
    assert book.pos["SPY"].days == 1


@pytest.mark.parametrize("leave", [True, False])
def test_time_or_signal_after_tenth_close(leave):
    book = Ledger(TERMS, False)
    book.entries["SPY"] = (D(2), D(5))
    for i in range(10):
        step(
            book,
            DAY + timedelta(days=i),
            DAY + timedelta(days=i + 1),
            spy_sig=Signal(False, leave and i == 9, D(1)),
        )
    assert book.exits["SPY"] == ("signal" if leave else "time")


def test_final_cost_depletion_does_not_double_count():
    book = Ledger(TERMS, True)
    book.cash = D(-999)
    book.pos["SPY"] = Position(D(10), D(50), D(1000), DAY)
    step(book, END, qqq_sig=BUY)
    assert book.closes[-1][1] == 1 and book.cash == D("-.54945")
    assert book.exhaustion == (END, "after_forced", book.cash)
    assert [t.reason for t in book.trades] == ["forced"] and not book.entries


def test_exact_zero_close_and_negative_open():
    book = Ledger(TERMS, False)
    book.cash = D(-20000)
    book.pos["SPY"] = Position(D(300), D(90), D(30000), DAY)
    step(book, START, START + timedelta(days=1), candle(60, 60, 60, 60))
    assert book.exhaustion == (START, "open", -2000)
    r = summary(book)
    assert r["reason"] == "CAPITAL_EXHAUSTED" and r["N"] == 1 and r["mdd"] == D("1.2")
    assert r["t"] is r["cagr"] is None and set(r["monthly_returns"].values()) == {None}
    book = Ledger(TERMS, False)
    book.cash = D(-99)
    book.pos["SPY"] = Position(D(1), D(80), D(100), DAY)
    step(book, DAY, DAY + timedelta(days=1), candle(close=99))
    assert book.exhaustion == (DAY, "close", 0) and book.trades[0].reason == "capital_exhausted"


def test_indicators_seed_and_equal_smas():
    ind = Indicators()
    for _ in range(200):
        sig = ind.update(candle())
    assert sig == Signal(False, False, D(2))
    sig = ind.update(candle(105, 110, 105, 108))
    assert sig.atr == D("2.8") and sig.leave and not sig.enter


def test_thresholds():
    for n in (99, 100, 101):
        for eps in (D("-.00001"), D(0), D(".00001")):
            g = gates(
                n, D(".01"), D(2) + eps, D(".15") + eps, D(".2") + eps, D(1), [D(1)] * 3, [D(1)] * 2
            )
            assert g["trades"] == (n >= 100)
            assert g["monthly"] == g["cagr"] == (eps >= 0)
            assert g["mdd"] == (eps <= 0)


def artificial_days():
    days = [date(2004, 1, 2) + timedelta(days=i) for i in range(204)]
    days += [date(2008, 12, 31), START, date(2009, 1, 5)]
    for year in range(2009, 2027):
        for month in range(1, 13):
            d = date(year, month, 15)
            if d < END:
                days.append(d)
    return [*days, END]


def test_csv_study_and_calendar_gates(tmp_path):
    days = artificial_days()
    paths = {}
    for s in SYMBOLS:
        paths[s] = tmp_path / (s + ".csv")
        with paths[s].open("w", newline="") as out:
            w = csv.writer(out)
            w.writerow("date open high low close".split())
            for d in days:
                w.writerow([d, 100, 101, 99, 100])
    r = study(paths, TERMS, days)
    assert r["judgment"] == r["zero_cost"] and r["judgment"]["N"] == 0
    assert r["judgment"]["t"] is None and len(r["judgment"]["monthly_returns"]) == 214
    assert json.dumps(r, default=str) == json.dumps(
        study(dict(reversed(paths.items())), TERMS, days), default=str
    )
    with pytest.raises(ValueError, match="non-session"):
        study(paths, TERMS, [days[0], *days[2:]])
    assert study(paths, TERMS, sorted(days + [date(2015, 3, 9)]))["verdict"] == "INDETERMINATE"


@pytest.mark.parametrize(
    "bad",
    [
        "2004-01-02,1,2,0,1",
        "2004-01-02,1,2,1,3",
        "2004-01-02,NaN,2,1,1",
        "2004-01-02,1,2,1,1\n2004-01-02,1,2,1,1",
    ],
)
def test_csv_rejection(tmp_path, bad):
    p = tmp_path / "input.csv"
    p.write_text("date,open,high,low,close\n" + bad + "\n")
    with pytest.raises(ValueError):
        read_csv(p)


def test_first_last_signal_and_counterfactual_ledgers(tmp_path, monkeypatch):
    from richletsgo.research import d109_index as model

    days = sorted(set(artificial_days() + [date(2026, 10, 29)]))
    paths = {}
    for sym in SYMBOLS:
        paths[sym] = tmp_path / (sym + ".csv")
        with paths[sym].open("w", newline="") as out:
            writer = csv.writer(out)
            writer.writerow("date open high low close".split())
            for d in days:
                writer.writerow([d, 100, 101, 99, 100])
    signal_days = {date(2008, 12, 31), START, date(2026, 10, 29), END}

    class Scripted:
        def __init__(self):
            self.i = 0

        def update(self, _):
            d = days[self.i]
            self.i += 1
            return Signal(d in signal_days, d == date(2009, 1, 5), D(1))

    monkeypatch.setattr(model, "Indicators", Scripted)
    r = study(paths, TERMS, days)
    primary = r["judgment"]
    assert primary["N"] == 4 and primary["exit_reasons"] == {"signal": 2, "forced": 2}
    assert len(primary["monthly_returns"]) == 214
    assert primary["E_end"] == INITIAL + sum(primary["symbol_pnl"].values())
    assert primary["E_end"] < r["zero_cost"]["E_end"] == INITIAL
    assert sum(r["zero_cost"]["costs"].values()) == 0
    assert primary["monthly_returns"]["2009-01"] < 0 and primary["monthly_returns"]["2026-10"] < 0
    assert primary["monthly_returns"]["2009-02"] == 0


def test_attribution_and_trim_101():
    from richletsgo.research.d109_index import Trade

    b = Ledger(TERMS, False)
    b.closes = [(d, INITIAL) for d in artificial_days() if START <= d <= END]
    b.closes.append((date(2014, 12, 31), D(10001)))
    b.trades = [Trade("SPY", DAY, date(2015, 1, 2), 1, "signal", D(1)) for _ in range(100)]
    b.trades.append(Trade("QQQ", date(2021, 1, 4), END, 2, "forced", D(10)))
    b.cash = INITIAL + 110
    r = summary(b)
    assert r["top_removed"] == 6 and r["trimmed_pnl"] == 95
    assert r["subperiod_pnl"] == [100, 0, 10] and r["symbol_pnl"] == {"QQQ": 10, "SPY": 100}
    assert r["monthly_returns"]["2014-12"] == D(".0001")
    assert r["monthly_returns"]["2015-01"] == INITIAL / D(10001) - 1


def test_rsi_flat_rising_and_exact_threshold():
    from collections import deque

    ind = Indicators()
    for price in range(10, 220):
        ind.update(candle(price, price, price, price))
    assert ind.loss == 0 and ind.gain > 0
    # Warm history has SMA200 < current close. A flat tick halves G and L equally.
    ind.closes = deque([20.0] * 199 + [100.0], maxlen=200)
    ind.gain, ind.loss = 1.0, 9.0
    assert not ind.update(candle()).enter
    ind.gain, ind.loss = 1.0, 9.1
    assert ind.update(candle()).enter


def test_future_bar_changes_fill_not_reservation():
    books = [Ledger(TERMS, False), Ledger(TERMS, False)]
    for b in books:
        step(b, DAY, DAY + timedelta(days=1), spy_sig=BUY)
    assert books[0].entries == books[1].entries
    for b, price in zip(books, [100, 125], strict=True):
        step(
            b, DAY + timedelta(days=1), DAY + timedelta(days=2), candle(price, price, price, price)
        )
    assert books[0].pos["SPY"].qty == books[1].pos["SPY"].qty == 150
    assert books[1].open_limit_excess == 1


def test_depletion_at_zero_final_and_earlier_close_priority():
    b = Ledger(TERMS, True)
    b.pos["SPY"] = Position(D(10), D(50), D(1000), DAY)
    b.cash = -D(999) * (1 - D(".00055"))
    step(b, END)
    assert b.cash == 0 and b.exhaustion == (END, "after_forced", 0)
    assert [tr.reason for tr in b.trades] == ["forced"]
    b = Ledger(TERMS, False)
    b.cash = -D(990)
    b.pos["SPY"] = Position(D(10), D(50), D(1000), DAY)
    step(b, END, spy=candle(close=99))
    assert b.exhaustion == (END, "close", 0) and [tr.reason for tr in b.trades] == [
        "capital_exhausted"
    ]


def test_already_split_normalized_csv_preserves_dividend_gap(tmp_path):
    p = tmp_path / "adjusted-for-split-only.csv"
    # Producer applied 2:1 to all four first-session prices. Third day's dividend stays in price.
    p.write_text(
        "date,open,high,low,close\n2009-01-02,50.0,52.0,49.0,51.0\n"
        "2009-01-05,51.0,52.0,50.0,51.0\n2009-01-06,50.0,51.0,49.0,50.0\n"
    )
    bars = list(read_csv(p).values())
    assert bars[0] == Bar(*(D(v) / 2 for v in (100, 104, 98, 102)))
    assert bars[1].close - bars[2].open == 1


def test_cli_synthetic_manifest_and_once_marker(tmp_path, monkeypatch):
    import hashlib
    import importlib.util
    import sys
    from pathlib import Path
    from types import SimpleNamespace

    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("study_cli", root / "tools/d109_study.py")
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    monkeypatch.setattr(
        cli.subprocess, "check_output", lambda args, **_: "" if "status" in args else "synthetic"
    )
    days = artificial_days()
    calendar = SimpleNamespace(
        sessions_in_range=lambda *_: [SimpleNamespace(date=lambda d=d: d) for d in days]
    )
    monkeypatch.setitem(
        sys.modules, "exchange_calendars", SimpleNamespace(get_calendar=lambda *_, **kw: calendar)
    )
    monkeypatch.setattr(cli.importlib.metadata, "version", lambda _: "fixture")
    data = tmp_path / "D109-etf"
    data.mkdir()
    symbols = {}
    for sym in SYMBOLS:
        csv_path = data / (sym + ".csv")
        csv_path.write_text(
            "date,open,high,low,close\n" + "".join(f"{d},20,21,19,20\n" for d in days)
        )
        symbols[sym] = {
            "frozen": {
                "file": f"docs/reports/D109-etf/{sym}.csv",
                "rows": len(days),
                "sha256": cli.digest(csv_path),
            },
            "contract": {"symbol": sym + "USDT", "qtyStep": "0.01", "minOrderQty": "0.01"},
        }
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            dict(
                decision="D109",
                frozen=True,
                freeze_stopped=[],
                stage1_data_status="COMPLETE",
                symbols=symbols,
                calendar=dict(name="XNYS", version="fixture", sessions=len(days)),
                range=["2004-01-02", "2026-10-30"],
            )
        )
    )
    reg = tmp_path / "reg.json"
    reg.write_text(
        json.dumps(
            dict(
                code="synthetic",
                manifest_sha256=cli.digest(manifest),
                spec_sha256=cli.digest(root / "docs/tasks/M2-12-d109-index-dip.md"),
            )
        )
    )
    campaign = tmp_path / "campaign"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "tool",
            "--manifest",
            str(manifest),
            "--registration",
            str(reg),
            "--campaign",
            str(campaign),
        ],
    )
    cli.main()
    assert (campaign / "run-started").read_text() == hashlib.sha256(reg.read_bytes()).hexdigest()
    assert json.loads((campaign / "result.json").read_bytes())["judgment"]["verdict"] == "NO_GO"
    with pytest.raises(FileExistsError):
        cli.main()
    with (data / "SPY.csv").open("a") as out:
        out.write("\n")
    with pytest.raises(SystemExit):
        cli.main()
