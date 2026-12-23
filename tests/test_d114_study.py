"""D114 PR 2 end to end on a synthetic exchange: collect, audit, register, run once, report."""

import csv
import importlib.util
import json
import subprocess
import sys
from contextlib import nullcontext
from decimal import Decimal
from pathlib import Path

import pytest
from d114_fixtures import (
    OLD,
    START,
    TINY_COIN,
    TINY_STOCK,
    Exchange,
    FakeD98,
    W,
    client,
    item,
    pool,
    stock,
    table,
)
from d114_strategy_fixtures import walk

from richletsgo.backtest.codec import digest, encode
from richletsgo.research.d114 import bundle as metadata
from richletsgo.research.d114 import device, gate1, pipeline, report, study
from richletsgo.research.d114.collect import Collector
from richletsgo.research.d114.contracts import ContractId
from richletsgo.research.d114.evidence import parse_evidence
from richletsgo.research.d114.rules import DAY, FIVE, HOUR, WEEK, InputError
from richletsgo.research.d114.specs import inverse_power_of_ten, power_of_ten
from richletsgo.research.d114.store import Store

ROOT = Path(__file__).resolve().parents[1]
A = ContractId("SYNAUSDT", OLD)
GONE = ContractId("SYNGONEUSDT", OLD)
CALENDAR = {"source": "synthetic", "version": "1", "calendars": {"XNYS": []}}
# Regular sessions on weekdays only, 14:30 to 21:00 UTC.
REGULAR = [
    [day + 14 * HOUR + HOUR // 2, day + 21 * HOUR, "regular"]
    for day in range(START, W + WEEK, DAY)
    if (day // DAY + 3) % 7 < 5
]


class Clock:
    def __init__(self):
        self.now = W + 30 * DAY

    def __call__(self):
        self.now += 1
        return self.now


class Moving(Exchange):
    """An exchange whose five-minute bars move enough to trade."""

    def __init__(self, market, seeds, funding="0.0001"):
        super().__init__(market)
        self.paths = {s: walk(seed, START, W + WEEK, move=0.005) for s, seed in seeds.items()}
        self.turnover.default_factory = lambda: "9000000"

    def _rows(self, tail, path, q):
        rows = super()._rows(tail, path, q)
        if tail == "kline" and q["interval"] == "5":
            bars = self.paths[q["symbol"]]
            return [[str(t), *map(str, bars[t]), "2", "60000"] for t in (int(r[0]) for r in rows)]
        return rows


class MovingD98(FakeD98):
    def __init__(self, exchange):
        super().__init__({s: "9000000" for s in exchange.paths})
        self.paths = exchange.paths

    def candles(self, contract, start, end):
        path, result = self.paths[contract.symbol], {}
        for hour in range(-(-start // HOUR) * HOUR, end, HOUR):
            parts = [path[t] for t in range(hour, hour + HOUR, FIVE) if t in path]
            if len(parts) == 12:
                made = parts[0][0], max(p[1] for p in parts), min(p[2] for p in parts)
                result[hour] = (*map(str, made), str(parts[-1][3]), "24", "720000")
        return result

    def funding(self, contract, start, end):
        return [(t, "0.0001") for t in self.settlements(contract, start, end)]


def coin_case(directory):
    exchange = Moving(TINY_COIN, {"SYNAUSDT": 1, "SYNBUSDT": 2})
    exchange.trading = [item("SYNAUSDT"), item("SYNBUSDT")]
    source = pool(
        ("SYNAUSDT", OLD, "SYNA", None),
        ("SYNBUSDT", OLD, "SYNB", None),
        ("SYNOLDUSDT", OLD, "SYNOLD", W + DAY),
    )
    _, api = client(exchange, TINY_COIN, {"SYNAUSDT", "SYNBUSDT"})
    store = Store(directory / "d114-coin.sqlite", TINY_COIN)
    taken = metadata.coin_bundle(api, source, Clock())
    return exchange, api, store, taken, table(TINY_COIN, digest(taken)), MovingD98(exchange)


def stock_case(directory):
    """One trading stock and one that ended without lot rules, risk table or one mark."""
    end = W + 4 * DAY
    exchange = Moving(TINY_STOCK, {"SYNAUSDT": 3, "SYNGONEUSDT": 4})
    exchange.trading = [stock("SYNAUSDT")]
    exchange.closed = [stock("SYNGONEUSDT", OLD, "Closed", end) | {"lotSizeFilter": {}}]
    exchange.closed[0]["priceFilter"] = {}
    missing = range(W, end, 8 * HOUR)
    exchange.missing = {("mark-price-kline", "SYNGONEUSDT", t) for t in missing}
    _, api = client(exchange, TINY_STOCK)
    store = Store(directory / "d114-stock.sqlite", TINY_STOCK)
    taken = metadata.stock_bundle(api, api._transport, Clock())
    for row in taken["tiers"]:
        if row["symbol"] == "SYNGONEUSDT":
            row |= {"rows": [], "refused": "retCode 10001"}
    names = (
        "tickSize",
        "qtyStep",
        "minOrderQty",
        "minNotionalValue",
        "maxMktOrderQty",
        "risk_tiers",
        "mark",
    )
    absent = [
        {"symbol": "SYNGONEUSDT", "launch": OLD, "notice": "search log", "item": name}
        for name in names
    ]
    return exchange, api, store, taken, table(TINY_STOCK, digest(taken), no_copies=absent), None


def prepared(directory, name):
    exchange, api, store, taken, raw, d98 = (coin_case if name == "coin" else stock_case)(directory)
    store.save_document("bundle", taken)
    proof = parse_evidence(raw, store.market)
    snapshot = exchange.trading if name == "stock" else None
    contracts = pipeline.population(store, proof, snapshot)
    collector = Collector(store, api)
    if name == "stock":
        pipeline.collect_hourly(collector, api._transport, contracts)
    pipeline.select(store, contracts, proof, d98)
    pipeline.collect_selected(collector, api._transport, contracts, proof, d98)
    audit = pipeline.audit(store, contracts, proof, d98, snapshot)
    assert audit["body"]["problems"] == [] and audit["body"]["gate2_problems"] == []
    inputs = study.load_inputs(store, contracts, proof, audit["body"], REGULAR, d98, snapshot or ())
    return store, inputs, device.input_document(store, inputs, audit["sha256"], raw), raw


@pytest.fixture(scope="module", params=["coin", "stock"])
def case(request, tmp_path_factory):
    directory = tmp_path_factory.mktemp(request.param)
    store, inputs, document, raw = prepared(directory, request.param)
    yield store, inputs, document, raw
    store.close()


@pytest.fixture
def open_gate(monkeypatch):
    """Let gate 2 run whatever the synthetic average is; the verdict itself is tested elsewhere."""
    real = gate1.judge

    def judge(trades, unresolved=0):
        return real(trades, unresolved) | {"verdict": gate1.PASS, "reason": None}

    monkeypatch.setattr(study.gate1, "judge", judge)


FACTS = {"registration_sha256": "r", "runs": 1, "excluded_unproven": {}}


def rows(text):
    return list(csv.DictReader(text.splitlines()))


def test_too_few_trades_leave_gate_2_unrun_with_nulls(case):
    _, inputs, _, _ = case
    outcome = study.run(inputs)
    assert outcome.gate1["verdict"] == outcome.verdict == "UNDECIDED"
    texts = report.files(inputs, outcome, FACTS)
    name = inputs.market.name
    assert set(texts) == {f"D114-{name}-{x}" for x in ("result.md", "result.json", "signals.csv")}
    body = json.loads(texts[f"D114-{name}-result.json"])
    two = body["gate2"]
    assert two["verdict"] == "NOT_RUN" and "UNDECIDED" in two["reason"]
    assert all(two[k] is None for k in ("end", "annual_return", "max_drawdown", "trades"))
    assert body["reference_index"] is None and body["reference_index_reason"]
    assert body["auxiliary"]["status"] == "경고 평가 불가"
    ledger = rows(texts[f"D114-{name}-signals.csv"])
    assert len(ledger) == body["signals"]["total"]["breakouts"]
    traded = [r for r in ledger if r["outcome"] == "trade"]
    assert len(traded) == body["gate1"]["trades"] > 0
    assert sum(Decimal(r["net_r"]) for r in traded) / len(traded) == pytest.approx(
        Decimal(body["gate1"]["mean_net_r"])
    )


def test_the_same_inputs_give_the_same_bytes(case, open_gate):
    _, inputs, _, _ = case
    first = report.files(inputs, study.run(inputs), FACTS)
    assert first == report.files(inputs, study.run(inputs), FACTS)


def test_gate_2_report_agrees_with_its_ledgers(case, open_gate):
    _, inputs, _, _ = case
    outcome = study.run(inputs)
    texts = report.files(inputs, outcome, FACTS)
    prefix = f"D114-{inputs.market.name}"
    body = json.loads(texts[f"{prefix}-result.json"])
    two = body["gate2"]
    book, days = rows(texts[f"{prefix}-account.csv"]), rows(texts[f"{prefix}-days.csv"])
    traded = [r for r in book if r["outcome"] == "trade"]
    assert len(traded) == two["trades"] > 0 and len(days) == 7
    assert sum(Decimal(r["net"]) for r in traded) == pytest.approx(
        Decimal(two["end"]) - 10_000, abs=Decimal("1e-15")
    )
    assert Decimal(days[-1]["end"]) == Decimal(two["end"])
    assert sum(int(d["entries"]) for d in days) == two["trades"]
    assert two["signals_after_end"] == 0
    accepted = body["signals"]["total"]["accepted"]
    assert accepted == two["trades"] + two["held_signals"] + sum(two["refused"].values())
    assert set(two["contention"]) == {"liquidations_at_open", "stop_and_liquidation_in_bar"}
    assert two["contention"]["liquidations_at_open"]["count"] == 0
    goal = two["daily_goal"]
    assert goal["calendar_days"]["days"] == 7
    assert goal["open_days"]["days"] == (7 if inputs.market.name == "coin" else 5)
    costs = two["costs"]
    parts = sum(Decimal(costs[k]) for k in ("fee", "slippage", "funding_net_paid"))
    assert parts == pytest.approx(Decimal(costs["total"]))


def test_coin_report_always_opens_with_the_survivorship_warning(tmp_path, open_gate):
    store, inputs, _, _ = prepared(tmp_path, "coin")
    texts = report.files(inputs, study.run(inputs), FACTS)
    body = json.loads(texts["D114-coin-result.json"])
    assert report.SURVIVAL in body["warnings"] and report.DEMO in body["warnings"]
    assert body["closed_stocks"] is None
    head = texts["D114-coin-result.md"].split("## ")[0]
    assert "판정" in head and report.SURVIVAL in head and report.DEMO in head
    assert "입력 미입증 제외 0건" in texts["D114-coin-result.md"]
    dropped = FACTS | {"excluded_unproven": {"linear:SYNGONEUSDT:1": "no resumption notice"}}
    for texts in (
        report.files(inputs, study.run(inputs), dropped),
        report.undecided(TINY_COIN, "x", dropped),
    ):
        assert report.UNPROVEN.format(1) in texts["D114-coin-result.md"].split("## ")[0]
        found = json.loads(texts["D114-coin-result.json"])["identity"]["excluded_unproven"]
        assert found == dropped["excluded_unproven"]
    broken = report.undecided(TINY_COIN, "x", FACTS)
    assert report.SURVIVAL in broken["D114-coin-result.md"]
    assert json.loads(broken["D114-coin-result.json"])["gate1"] is None
    store.close()


def test_closed_stock_substitutes_are_counted_per_gate(tmp_path, open_gate):
    store, inputs, document, _ = prepared(tmp_path, "stock")
    assert inputs.reference.contracts == (A,)
    assert document["reference"]["contracts"] == [A.text()]
    outcome = study.run(inputs)
    texts = report.files(inputs, outcome, FACTS)
    body = json.loads(texts["D114-stock-result.json"])
    assert body["warnings"] == []
    found = body["closed_stocks"]
    assert set(found["contracts_with_substitutes"]) == {GONE.text()}
    lots = {
        "maxMktOrderQty",
        "minNotionalValue",
        "minOrderQty",
        "qtyStep",
        "risk_tiers",
        "tickSize",
    }
    assert set(found["contracts_with_substitutes"][GONE.text()]) == lots
    # Gate 1 needs only the tick and the marks; gate 2 used every substitute.
    ones = [t for t in outcome.followed[GONE].trades]
    assert found["gate1"]["trades_by_item"] == {"tickSize": len(ones)}
    assert found["gate1"]["trades_with_substitutes"] == len(ones) > 0
    settled = sum(len(t.settled) for t in ones)
    assert found["gate1"]["mark_settlements"] == settled
    mine = [c for c in outcome.account.closed if c.position.order.signal.contract == GONE]
    assert found["gate2"]["trades_with_substitutes"] == len(mine) > 0
    assert found["gate2"]["trades_by_item"] == dict.fromkeys(sorted(lots), len(mine))
    for done in mine:
        price = done.position.order.signal.reference
        assert done.position.quantity % inverse_power_of_ten(price) == 0
        assert done.position.order.stop % power_of_ten(price / 10_000) == 0
    # A mark that was never served is replaced by the trade open of the same instant only.
    mark, substituted = inputs.feed.mark(GONE, W + 8 * HOUR)
    bars = inputs.feed.bars(GONE, W + 8 * HOUR, W + 8 * HOUR + FIVE)
    assert substituted and mark == bars[W + 8 * HOUR][0]
    with pytest.raises(InputError, match="no settlement mark"):
        inputs.feed.mark(GONE, W + 9 * HOUR)
    store.close()


def test_unproven_account_rules_stop_only_gate_2(tmp_path, open_gate):
    store, inputs, _, _ = prepared(tmp_path, "coin")
    blocked = study.Inputs(
        **{
            **{f: getattr(inputs, f) for f in inputs.__dataclass_fields__},
            "audit": inputs.audit | {"gate2_inputs": "UNDECIDED"},
        }
    )
    outcome = study.run(blocked)
    assert outcome.gate1["verdict"] == "PASS" and outcome.account is None
    assert outcome.verdict == "UNDECIDED" and "unproven" in outcome.gate2_reason
    two = json.loads(report.files(blocked, outcome, FACTS)["D114-coin-result.json"])["gate2"]
    assert two["verdict"] == "UNDECIDED" and two["end"] is None
    with pytest.raises(InputError, match="not READY"):
        study.load_inputs(
            store,
            inputs.contracts,
            inputs.evidence,
            inputs.audit | {"status": "INPUT_UNDECIDED"},
            REGULAR,
            inputs.feed.d98,
        )
    store.close()


# --- one-shot device -------------------------------------------------------------------------

CODE = {path: "object" for path in device.CODE}


def registered(market, document):
    env = device.environment(CALENDAR)
    return device.registration(market, document, CODE, "commit", env), env


def test_registration_names_everything_and_every_difference_blocks_the_run(case):
    store, inputs, document, raw = case
    market = inputs.market
    value, env = registered(market, document)
    device.check_static(value, market, CODE, env)
    device.check_inputs(value, document, value["inputs_sha256"])
    inner = value["inputs"]
    assert inner["evidence"] == raw and inner["F"] and inner["audit"]["status"] == "READY"
    assert inner["series"]["trade5"]["rows"] > 0 and len(inner["series"]["trade5"]["sha256"]) == 64
    assert set(inner["contracts"]) == {c.text() for c in inputs.specs}
    if market.name == "coin":
        states = {(r["symbol"], r["included"]) for r in inner["population"]}
        assert ("SYNOLDUSDT", False) in states and inner["status_counts"]["Closed"] == 1
    # Prices never enter the published registration.
    price = str(next(iter(inputs.feed.bars(A, W, W + FIVE).values()))[1])
    assert f'"{price}"' not in encode(value)

    other = TINY_STOCK if market.name == "coin" else TINY_COIN
    with pytest.raises(ValueError, match="another market"):
        device.check_static(value, other, CODE, env)
    with pytest.raises(ValueError, match="code differs"):
        device.check_static(value, market, CODE | {device.CODE[0]: "changed"}, env)
    with pytest.raises(ValueError, match="calendar differs"):
        device.check_static(value, market, CODE, env | {"calendar_sha256": "x"})
    for change in (
        {"rule": value["rule"] | {"common_hash": "0" * 64}},
        {"inputs": inner | {"data_hash": "x"}},
        {"schema": "other"},
    ):
        with pytest.raises(ValueError):
            device.check_static(value | change, market, CODE, env)
    with pytest.raises(ValueError, match="inputs differ"):
        device.check_inputs(value, document | {"data_hash": "x"}, value["inputs_sha256"])
    with pytest.raises(ValueError, match="not frozen"):
        device.check_inputs(value, document, None)


def test_a_run_leaves_its_start_record_first_and_happens_once(tmp_path):
    seen = []

    def compute():
        seen.append(device.start_record(tmp_path, TINY_COIN).exists())
        return {"D114-coin-result.json": "{}\n"}

    hashes = device.run_once(tmp_path, TINY_COIN, FACTS, compute)
    assert seen == [True] and set(hashes) == {"D114-coin-result.json"}
    sums = (tmp_path / "D114-coin-SHA256SUMS").read_text(encoding="utf-8")
    assert sums == f"{hashes['D114-coin-result.json']}  D114-coin-result.json\n"
    with pytest.raises(FileExistsError):
        device.run_once(tmp_path, TINY_COIN, FACTS, compute)
    assert seen == [True]
    # The other market has its own record.
    device.run_once(tmp_path, TINY_STOCK, FACTS, lambda: {"D114-stock-result.json": "{}\n"})


@pytest.mark.parametrize("error", [InputError("late contradiction"), KeyError("bug")])
def test_a_failed_run_is_recorded_and_never_repeated(tmp_path, error):
    def compute():
        raise error

    if isinstance(error, InputError):
        device.run_once(tmp_path, TINY_COIN, FACTS, compute)
        body = json.loads((tmp_path / "D114-coin-result.json").read_text(encoding="utf-8"))
        assert (body["verdict"], body["reason"]) == ("UNDECIDED", "late contradiction")
        assert body["warnings"]
    else:
        with pytest.raises(KeyError):
            device.run_once(tmp_path, TINY_COIN, FACTS, compute)
        failure = json.loads((tmp_path / "D114-coin-failure.json").read_text(encoding="utf-8"))
        assert failure["error"] == "KeyError"
        assert not (tmp_path / "D114-coin-result.json").exists()
    with pytest.raises(FileExistsError):
        device.run_once(tmp_path, TINY_COIN, FACTS, lambda: {})


@pytest.fixture
def tool(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "tools"))
    monkeypatch.delitem(sys.modules, "d114_collect", raising=False)
    spec = importlib.util.spec_from_file_location("d114_study_tool", ROOT / "tools/d114_study.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("name", ["coin", "stock"])
def test_command_registers_then_runs_one_market_alone(tmp_path, monkeypatch, tool, name):
    work, reports = tmp_path / "work", tmp_path / "reports"
    work.mkdir(), reports.mkdir()
    store, inputs, _, raw = prepared(work, name)
    market = store.market
    store.close()
    evidence_path = tmp_path / "evidence.json"
    evidence_path.write_text(encode(raw), encoding="utf-8")
    calendar = CALENDAR | {"calendars": {"XNYS": REGULAR}}
    opened = []

    def source(market_name, directory, workers):
        opened.append(market_name)
        return nullcontext(inputs.feed.d98)

    replaced = {
        "MARKETS": {name: market},
        "REPORTS": reports,
        "refuse_published": lambda market: None,
        "require_merged": lambda root: "commit",
        "verify_rules": lambda root: None,
        "load_settings": lambda path: (work, "url"),
        "read": lambda file: calendar,
        "code_objects": lambda: CODE,
        "coin_source": source,
        "load_snapshot": lambda path: {"stock": [stock("SYNAUSDT")]},
        "blob": lambda path: (work / Path(path).name).read_bytes(),
    }
    for key, value in replaced.items():
        monkeypatch.setattr(tool, key, value)

    def command(*args):
        base = ["d114_study.py", name, *args, "--config", "c", "--evidence", str(evidence_path)]
        monkeypatch.setattr(sys, "argv", base)
        tool.main()

    with pytest.raises(SystemExit):
        command("run")  # without --single-run
    command("register")
    path = work / f"D114-{name}-registration.json"
    value = json.loads(path.read_text(encoding="utf-8"))
    # Registering again, for example after a code review, keeps the same frozen inputs.
    command("register")
    assert json.loads(path.read_text(encoding="utf-8")) == value
    good = path.read_bytes()
    path.write_text(encode(value | {"inputs_sha256": "x"}), encoding="utf-8")
    with pytest.raises(ValueError):
        command("run", "--single-run")
    assert not device.start_record(work, market).exists()
    path.write_bytes(good)
    command("run", "--single-run")
    body = json.loads((work / f"D114-{name}-result.json").read_text(encoding="utf-8"))
    assert body["identity"]["registration_sha256"] == digest(value)
    assert body["identity"]["runs"] == 1 and body["identity"]["boundary_incidents"] == 0
    with pytest.raises(SystemExit, match="never repeated"):
        command("run", "--single-run")
    # Nothing of the other market was opened or written.
    other = "stock" if name == "coin" else "coin"
    assert set(opened) == {name}
    assert not [p.name for p in work.iterdir() if other in p.name.lower()]


def git(folder, *args):
    author = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run(["git", "-C", str(folder), *author, *args], check=True, capture_output=True)


@pytest.fixture
def old_checkout(tmp_path, monkeypatch, tool):
    """A clone at the registration commit, and a second clone that can publish to its origin."""
    origin, writer, old = (tmp_path / n for n in ("origin.git", "writer", "old"))
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(writer)], check=True)
    reports = writer / "docs/reports"
    reports.mkdir(parents=True)
    (reports / "D114-coin-registration.json").write_text("{}", encoding="utf-8")
    git(writer, "checkout", "-q", "-B", "main")
    git(writer, "add", "."), git(writer, "commit", "-qm", "register")
    git(writer, "push", "-q", "origin", "main")
    subprocess.run(["git", "clone", "-q", str(origin), str(old)], check=True)

    def publish(name):
        """The only outcome of its market on origin/main."""
        for earlier in reports.glob(f"{name[:9]}*"):
            if "registration" not in earlier.name:
                earlier.unlink()
        (reports / name).write_text("{}", encoding="utf-8")
        git(writer, "add", "."), git(writer, "commit", "-qm", name)
        git(writer, "push", "-q", "origin", "main")

    monkeypatch.setattr(tool, "ROOT", old)
    monkeypatch.setattr(tool, "REPORTS", old / "docs/reports")
    return origin, old, publish


def test_an_older_merged_checkout_sees_the_result_published_later(monkeypatch, tool, old_checkout):
    _, old, publish = old_checkout
    reached = []

    def stop(*args, **kwargs):
        reached.append(args)
        raise SystemExit("went on")

    # The first thing after the check. Everything that opens data comes later.
    monkeypatch.setattr(tool, "require_merged", stop)
    monkeypatch.setattr(tool, "verify_rules", lambda root: None)
    for opener in ("Store", "dataset_lock", "coin_source", "load_settings"):
        monkeypatch.setattr(tool, opener, lambda *a, **k: pytest.fail("data was opened"))

    def command(*step):
        argv = ["d114_study.py", "coin", *step, "--config", "c", "--evidence", "e"]
        monkeypatch.setattr(sys, "argv", argv)
        tool.main()

    publish("D114-stock-result.json")  # the other market does not matter
    with pytest.raises(SystemExit, match="went on"):
        command("run", "--single-run")
    for name in ("result", "failure", "run"):
        publish(f"D114-coin-{name}.json")
        assert not (old / f"docs/reports/D114-coin-{name}.json").exists()
        for step in (("run", "--single-run"), ("register",)):
            with pytest.raises(SystemExit, match=f"D114-coin-{name}.json is published"):
                command(*step)
    assert len(reached) == 1


def test_an_unreachable_origin_or_a_local_result_also_stops(tool, old_checkout):
    origin, old, _ = old_checkout
    local = old / "docs/reports/D114-coin-result.json"
    local.write_text("{}", encoding="utf-8")
    with pytest.raises(SystemExit, match="already judged"):
        tool.refuse_published(TINY_COIN)
    local.unlink()
    tool.refuse_published(TINY_COIN)
    origin.rename(origin.with_name("moved.git"))
    with pytest.raises(SystemExit, match="could not be refreshed"):
        tool.refuse_published(TINY_COIN)
