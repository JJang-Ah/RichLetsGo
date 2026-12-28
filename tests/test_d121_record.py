"""The D121 forward record against a pretend exchange. No network and no real prices."""

import dataclasses
import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

np = pytest.importorskip("numpy")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
try:
    import d120_record as rec
    import d121_feed as feeds
    import d121_record as record
    import d121_replay as replay
    import d121_rules as rules
    import d121_small as small
    import d121_small_replay as small_replay
finally:
    sys.path.pop(0)

HOUR = feeds.HOUR_MS
START = 20 * 168  # Monday 2022-03-21
KNOWN = START - 10 * 24  # the frozen history ends here
SEEN = START - 30  # when the contracts were registered
LENGTH = START + 3 * 168
ENDED = START + 80  # the strongest coin stops trading here
COINS = [*rec.COINS, *(f"C{i:02}USDT" for i in range(9))]
GONE = "C00USDT"
EVERY = {GONE: 4, "C01USDT": 1}


class Exchange:
    """Answers like Bybit from generated prices and never shows a later hour."""

    def __init__(self):
        rng = np.random.default_rng(5)
        self.hour, self.calls = SEEN, []
        n = len(COINS)
        steps = rng.normal(0, 0.008, (LENGTH + 1, n))
        steps[:, 4:7] += [0.0010, 0.0006, 0.0004]
        price = np.exp(steps.cumsum(0) - steps[0]) * np.geomspace(300, 0.5, n)
        self.open, self.close = price[:-1].copy(), price[1:].copy()
        self.high = np.maximum(self.open, self.close) * 1.002
        self.low = np.minimum(self.open, self.close) * 0.998
        self.turnover = np.geomspace(4e7, 3e5, n) * rng.uniform(0.5, 1.5, (LENGTH, n))
        self.rate = rng.normal(0, 2e-4, (LENGTH + 1, n)).round(8)
        self.ended = {GONE: ENDED}
        self.missing = set()  # (symbol, hour)
        self.no_rate = set()
        self.notices = [self.notice(GONE, ENDED, ENDED - 48)]
        self.ids = {c: i + 1 for i, c in enumerate(COINS)}
        self.launches = dict.fromkeys(COINS, 0)
        self.unlisted, self.no_lot = set(), set()
        self.pages_fail = False

    def clock(self):
        return feeds.ORIGIN + self.hour * HOUR + 5 * 60_000

    def notice(self, symbol, end, published, title=None):
        at = np.datetime64(feeds.ORIGIN + end * HOUR, "ms").item()
        text = f"{at:%b} {at.day}, {at.year}, {at.hour % 12 or 12}:{at:%M%p} UTC"
        return {
            "title": title or f"Delisting  of {symbol} Perpetual Contract",
            "description": f"Bybit will be delisting the {symbol} Perpetual Contract at {text}.",
            "url": f"https://announcements.bybit.com/{symbol}-{published}",
            "publishTime": feeds.ORIGIN + published * HOUR,
            "dateTimestamp": 0,
        }

    def alive(self, symbol):
        return self.hour < self.ended.get(symbol, 10**9)

    def __call__(self, url):
        self.calls.append(url)
        if not url.startswith(feeds.API):
            if self.pages_fail:
                raise feeds.Later("no page")
            return b"<html>" + url.encode()
        parts = urlsplit(url[len(feeds.API) :])
        q = {k: v[0] for k, v in parse_qs(parts.query).items()}
        rows = getattr(self, parts.path.replace("/", "_").replace("-", "_"))(q)
        return json.dumps(
            {"retCode": 0, "retMsg": "", "result": {"list": rows, "nextPageCursor": ""}}
        ).encode()

    def span(self, q, a, b):
        first = -((feeds.ORIGIN - int(q[a])) // HOUR)
        return max(first, 0), min((int(q[b]) - feeds.ORIGIN) // HOUR, self.hour)

    def market_kline(self, q):
        s, j, out = q["symbol"], COINS.index(q["symbol"]), []
        first, last = self.span(q, "start", "end")
        for h in range(first, last + 1):
            end = self.ended.get(s, 10**9)
            if (s, h) in self.missing or h > end:
                continue
            values = [x[h, j] for x in (self.open, self.high, self.low, self.close, self.turnover)]
            if h == end:  # the flat bar that can follow a delisting
                values = [values[0]] * 4 + [0]
            elif h == self.hour:  # still open
                values = [values[0], values[0] * 1.0002, values[0], values[0] * 1.0001, 7.0]
            o, high, low, c, t = (repr(float(v)) for v in values)
            out.append([str(feeds.ORIGIN + h * HOUR), o, high, low, c, "1", t])
        assert len(out) <= int(q["limit"])
        return out[::-1]

    def settles(self, s, h):
        return h % EVERY.get(s, 8) == 0 and h < self.ended.get(s, 10**9)

    def market_funding_history(self, q):
        s, j = q["symbol"], COINS.index(q["symbol"])
        first, last = self.span(q, "startTime", "endTime")
        return [
            {
                "fundingRate": repr(float(self.rate[h, j])),
                "fundingRateTimestamp": str(feeds.ORIGIN + h * HOUR),
            }
            for h in range(last, first - 1, -1)
            if self.settles(s, h) and (s, h) not in self.no_rate
        ]

    def market_tickers(self, q):
        out = []
        for s in filter(self.alive, COINS):
            every = EVERY.get(s, 8)
            following = (self.hour // every + 1) * every
            out.append(
                {
                    "symbol": s,
                    "nextFundingTime": str(feeds.ORIGIN + following * HOUR),
                    "fundingIntervalHour": str(every),
                }
            )
        return out

    def market_instruments_info(self, q):
        out = []
        for s in [q["symbol"]] if "symbol" in q else filter(self.alive, COINS):
            if s in self.unlisted:
                continue
            alive = self.alive(s)
            out.append(
                {
                    "symbol": s,
                    "symbolId": self.ids[s],
                    "status": "Trading" if alive else "Closed",
                    "launchTime": str(feeds.ORIGIN + self.launches[s] * HOUR),
                    "fundingInterval": EVERY.get(s, 8) * 60,
                    "deliveryTime": "0" if alive else str(feeds.ORIGIN + self.ended[s] * HOUR),
                    "lotSizeFilter": {}
                    if s in self.no_lot
                    else {
                        "qtyStep": "0.1",
                        "minOrderQty": "0.1",
                        "minNotionalValue": "5",
                        "maxMktOrderQty": "100000",
                    },
                }
            )
        return out

    def announcements_index(self, q):
        shown = [n for n in self.notices if n["publishTime"] <= self.clock()]
        return shown[::-1] if q["page"] == "1" else []

    def history(self):
        """What d120-history.npz holds: the four coins, funding on the hour before it settled."""
        n, f = KNOWN + record.SHIFT, np.zeros((KNOWN + record.SHIFT, 4))
        rng = np.random.default_rng(6)
        early = np.exp(rng.normal(0, 0.008, (record.SHIFT, 4)).cumsum(0))
        early *= self.open[0, :4] / early[-1]
        joined = {}
        for k, x in zip("ohlc", (self.open, self.high, self.low, self.close), strict=True):
            joined[k] = np.r_[early * {"h": 1.001, "l": 0.999}.get(k, 1), x[:KNOWN, :4]]
        for h in range(8, KNOWN + 1, 8):
            f[h - 1 + record.SHIFT] = self.rate[h, :4]
        assert len(joined["c"]) == n
        return joined | {"f": f, "live": np.zeros(4, int)}


@pytest.fixture
def world(monkeypatch):
    return shortened(monkeypatch)


def shortened(monkeypatch):
    """A short history, and a rule that trades often enough to be tested."""
    monkeypatch.setattr(rec, "ORIGIN", np.datetime64("2021-08-02"))
    monkeypatch.setattr(record, "SHIFT", 91 * 24)
    monkeypatch.setattr(rec, "PLANS", {"often": ((0.72, 0.72, 0.72), rec.NO_LIMIT)})
    fit = rec.fit_stumps
    monkeypatch.setattr(rec, "fit_stumps", lambda x, y: fit(x, y, rounds=5))
    return Exchange()


def contracts(market):
    out = []
    for s in COINS:
        every = EVERY.get(s, 8)
        out.append(
            feeds.Contract(
                s, market.ids[s], feeds.ORIGIN, 0, "", every, (SEEN // every + 1) * every, SEEN
            )
        )
    return out


def trial(listed, key="one", start=START):
    return feeds.Identity("trial", "", start, feeds.pool_hash(listed), key)


class Setup:
    """Stores that survive while the runner is started again."""

    def __init__(self, market, folder=None, key="one"):
        self.market, self.history = market, market.history()
        self.listed = contracts(market)  # as registered, whatever the exchange does later
        paths = [folder / f"{n}.sqlite" if folder else ":memory:" for n in ("i", "b", "s")]
        self.store = feeds.Store(paths[0])
        self.base, self.small = record.Book(paths[1], "base"), record.Book(paths[2], "small")
        record.connect(self.store, (self.base, self.small), trial(self.listed, key))
        self.restart()

    def restart(self, listed=None):
        listed = listed or self.listed
        self.feed = feeds.Feed(self.store, listed, self.market, self.market.clock)
        self.runner = record.Runner(self.feed, self.history, self.base, self.small)

    def at(self, hour):
        self.market.hour = hour
        self.runner.tick()
        return self.runner.view()

    def rows(self, name):
        book = getattr(self, name)
        return book.db.execute(
            "select hour, stage, body from hours order by hour, stage"
        ).fetchall()


def checked(world):
    """22a's own calculation, from complete arrays instead of the feed."""
    past = replay.History(COINS, LENGTH, {GONE: ENDED}, {GONE: (0, ENDED)})
    past.close, past.turnover = world.close.copy(), world.turnover.copy()
    past.close[ENDED:, 4] = past.turnover[ENDED:, 4] = np.nan
    for j, s in enumerate(COINS):
        past.bars[s] = np.column_stack(
            [x[:, j] for x in (world.open, world.high, world.low, world.close)]
        )
        past.rates[s] = {h: float(world.rate[h, j]) for h in range(LENGTH) if world.settles(s, h)}
    past.bars[GONE][ENDED:] = np.nan
    weeks = [replay.decide(past, START), replay.decide(past, START + 168)]
    full = world.history()
    market = {
        k: np.r_[full[k], x[KNOWN : LENGTH // 24 * 24, :4]]
        for k, x in zip("ohlc", (world.open, world.high, world.low, world.close), strict=True)
    }
    f = np.zeros((LENGTH // 24 * 24 - KNOWN, 4))
    for h in range(KNOWN + 8, len(f) + KNOWN, 8):
        f[h - 1 - KNOWN] = world.rate[h, :4]
    market |= {"f": np.r_[full["f"], f], "live": full["live"]}
    base = replay.confidence_base(market, feeds.stamp(START)[:10])

    def confidence(hour, factor):
        return replay.delayed(base, record.SHIFT, hour, factor)

    return past, weeks, f, base, confidence


# --- the whole record -----------------------------------------------------------------------

STOP = START + 168 + 30


def test_hourly_restarted_and_late_runs_equal_the_checked_replay(world):
    steady, late = Setup(world), Setup(world)
    # hourly around both Mondays and the delisting, in jumps between them
    hours = [*range(START, START + 12), *range(START + 20, START + 78, 9)]
    hours += [*range(ENDED - 2, ENDED + 3), *range(START + 100, START + 165, 13)]
    hours += [*range(START + 166, START + 175), STOP]
    for i, hour in enumerate(hours):
        if i % 2:
            steady.restart()
        view = steady.at(hour)
        assert view["collecting"] is view["planning"] is None
        if hour > START:
            assert {view["base"]["status"], view["small"]["status"]} == {"running"}
            assert view["base"]["settled"] == feeds.stamp(hour)
            assert view["base"]["open"]["worth"] > 0
    view = late.at(STOP)
    assert view["base"]["status"] == view["small"]["status"] == "running"
    for name in ("base", "small"):
        assert steady.rows(name) == late.rows(name)
        assert getattr(steady, name).load() == getattr(late, name).load()

    past, weeks, f, base, confidence = checked(world)
    stored = [
        json.loads(b) for (b,) in steady.store.db.execute("select body from weeks order by hour")
    ]
    for week, kept in zip(weeks, stored, strict=True):
        assert week == {k: kept[k] for k in week}
    assert GONE in weeks[0]["weights"] and GONE in stored[1]["excluded"]
    assert np.abs(base[START + record.SHIFT :]).sum() > 5
    for j, coin in enumerate(rec.COINS):
        kept = steady.runner.confidence._funding(coin, STOP)
        assert (kept[:-1] == f[: STOP - KNOWN - 1, j]).all() and kept.any()
    result = replay.replay(past, weeks, STOP, confidence)
    settled = [json.loads(b)["equity"] for _, stage, b in steady.rows("base") if stage == "settled"]
    assert np.abs(np.array(settled[:-1]) - result["values"][:-1]).max() < 1e-12
    specs = dict.fromkeys(COINS, small.Spec(*(small.exact(x) for x in (0.1, 0.1, 5, 1e5))))
    reference = small_replay.run(past, weeks, STOP, confidence, 250, specs)
    settled = [
        json.loads(b)["equity"] for _, stage, b in steady.rows("small") if stage == "settled"
    ]
    assert np.abs(np.array(settled[:-1]) / 250 - reference["values"][:-1]).max() < 1e-12
    assert steady.base.weekly()[0] == (feeds.stamp(START + 1), 1.0)


def test_nothing_happens_before_the_start_and_the_first_hours_are_empty(world):
    run = Setup(world)
    view = run.at(START - 1)
    assert view["base"]["status"] == view["small"]["status"] == "waiting" and view["week"] is None
    view = run.at(START)
    assert view["base"]["status"] == "waiting" and not run.rows("base")
    view = run.at(START + 1)
    assert (
        view["base"]["confirmed"]["equity"] == 1
        and view["base"]["confirmed"]["ledgers"]["R"]["quantity"] == {}
    )
    assert view["base"]["open"]["ledgers"]["R"]["quantity"]  # shown, not kept
    assert [r[1] for r in run.rows("base")] == ["settled"]


def test_an_undecided_monday_stops_both_after_one_settlement(world):
    run = Setup(world)
    run.at(START + 60)
    monday = START + 168
    world.missing = {("C08USDT", monday - 5)}  # never held, still unexplained
    view = run.at(monday + 9)
    assert "C08USDT" in view["planning"]["reason"] and view["week"] is None
    for name in ("base", "small"):
        assert view[name]["settled"] == feeds.stamp(monday + 1)
        assert run.rows(name)[-1][1] == "settled" and view[name]["behind"] == 8
        assert "undecided" in view[name]["problem"]["reason"]
    kept = [run.rows(n) for n in ("base", "small")]
    run.restart()
    run.at(monday + 10)
    assert [run.rows(n) for n in ("base", "small")] == kept
    world.calls.clear()
    run.at(monday + 10)
    asked = {c.split("symbol=")[1].split("&")[0] for c in world.calls if "kline" in c}
    assert "C08USDT" in asked and "C07USDT" not in asked  # only what is still missing
    world.missing = set()
    assert run.at(monday + 11)["base"]["status"] == "running"
    world2 = Setup(world)
    world2.at(monday + 11)
    assert world2.rows("base") == run.rows("base")


def test_a_real_shortage_ends_the_campaign(world):
    world.turnover[:, 8:] = 2.2e5  # just enough, until one quiet week
    world.turnover[START : START + 168, 8:] = 1000.0
    run = Setup(world)
    assert run.at(START + 5)["base"]["status"] == "running"
    view = run.at(START + 180)
    assert view["base"]["status"] == view["small"]["status"] == "ended"
    assert "eligible" in view["base"]["reason"]
    rows = run.rows("base")
    assert rows[-1][:2] == (START + 169, "settled") and rows[-2][:2] == (START + 169, "ended")
    run.at(START + 340)
    assert run.rows("base") == rows


def test_the_small_ledger_cannot_stop_the_base(world):
    steady, run = Setup(world), Setup(world)
    steady.at(START + 30)
    world.no_lot = {GONE}
    run.at(START)
    kept = run.store.db.execute("select * from limits order by symbol").fetchall()
    assert len(kept) == len(COINS) - 1
    view = run.at(START + 30)
    assert view["base"]["status"] == "running" and run.rows("base") == steady.rows("base")
    assert "no contract limits" in view["small"]["problem"]["reason"]
    assert GONE in view["limits"]["reason"] and view["collecting"] is view["planning"] is None
    assert view["small"]["settled"] == feeds.stamp(START + 1)
    # the late answer is added, what was kept stays, and the ledger goes on from where it stood
    world.no_lot = set()
    view = run.at(START + 30)
    now = run.store.db.execute("select * from limits order by symbol").fetchall()
    assert set(kept) < set(now) and len(now) == len(COINS) and view["limits"] is None
    assert run.rows("small") == steady.rows("small")


def test_last_weeks_limits_do_not_stand_in(world):
    run = Setup(world)
    run.at(START + 160)
    world.no_lot = set(COINS)
    view = run.at(START + 168 + 5)
    assert view["base"]["status"] == "running"
    assert view["small"]["settled"] == feeds.stamp(START + 169)
    assert "no contract limits" in view["small"]["problem"]["reason"]


def test_the_dashboard_accepts_what_the_recorder_writes(world, tmp_path):
    compare = pytest.importorskip("richletsgo_dashboard.compare")
    path, run = tmp_path / "d121-paper.json", Setup(world)

    def shown(hour):
        record.publish(path, run.at(hour))
        now = datetime.fromtimestamp(world.clock() / 1000, UTC)
        return compare.Comparison(None, tmp_path).read(now)["record"]

    assert shown(START - 1).base.status == shown(START).small.status == "waiting"
    assert shown(START + 1).base.total == 0
    read = shown(START + 170)
    assert (read.base.status, len(read.base.weekly), len(read.week.top)) == ("running", 2, 10)
    assert float(read.base.total) == pytest.approx(
        run.base.load()["account"]["strength"]["equity"]
        + run.base.load()["account"]["confidence"]["equity"]
        - 1
    )
    assert read.small.open.worth > 200 and set(read.week.weights) <= set(read.week.top)
    world.no_lot = set(COINS)
    world.missing = {("C08USDT", START + 330)}
    read = shown(START + 340)
    assert read.planning and read.base.behind == 3 and read.base.status == "late"


def test_a_verdict_can_close_a_copy_of_the_weekly_account(world):
    run = Setup(world)
    run.at(START + 168 + 5)
    rows = {(h, s): json.loads(b) for h, s, b in run.rows("base")}
    boundary = [k for k, row in rows.items() if "account" in row]
    assert boundary == [(START + 1, "settled"), (START + 169, "settled")]
    copy = rules.Account.load(rows[boundary[1]]["account"])
    before = copy.equity
    assert before == rows[boundary[1]]["equity"] and copy.strength.quantity
    assert copy.close(run.feed) < before and not copy.strength.quantity
    assert run.at(START + 168 + 6)["base"]["confirmed"]["ledgers"]["R"]["quantity"]


# --- which record the files belong to -------------------------------------------------------


def test_a_trial_cannot_become_the_record(world, monkeypatch):
    monkeypatch.setattr(record, "merged", lambda *words: ["abc"])
    monkeypatch.setattr(record, "check_code", lambda commit: None)
    merge = (feeds.ORIGIN + (START + 100) * HOUR) // 1000
    monkeypatch.setattr(record, "git", lambda *words: str(merge))
    run = Setup(world)
    run.at(START + 5)
    with pytest.raises(SystemExit, match="holds a trial"):
        record.register(run.store, (run.base, run.small))
    assert not run.store.one("select 1 from campaign")
    # files from before identities existed, or with only one ledger used, are refused as well
    store, books = feeds.Store(":memory:"), [record.Book(":memory:", r) for r in ("base", "small")]
    books[0].save({"hour": START, "stage": "traded"}, {})
    with pytest.raises(SystemExit, match="other records: base"):
        record.register(store, books)
    assert store.identity is None
    for table in ("weeks", "base", "bars"):
        store = feeds.Store(":memory:")
        with store.db:
            columns = len(store.db.execute(f"pragma table_info({table})").fetchall())
            store.db.execute(f"insert into {table} values({', '.join('1' * columns)})")
        with pytest.raises(SystemExit, match="other records: inputs"):
            record.register(store, [record.Book(":memory:", r) for r in ("base", "small")])


def test_registration_is_kept_and_can_be_finished(world, monkeypatch):
    monkeypatch.setattr(record, "merged", lambda *words: ["abc"])
    monkeypatch.setattr(record, "check_code", lambda commit: None)
    monkeypatch.setattr(record, "git", lambda *words: str(feeds.ORIGIN // 1000 + START * 3600 - 1))
    monkeypatch.setattr(feeds, "load_contracts", lambda path: contracts(world))
    store, books = feeds.Store(":memory:"), [record.Book(":memory:", r) for r in ("base", "small")]
    with pytest.raises(SystemExit, match="not registered"):
        record.connect(store, books)
    bind, books[1].bind = books[1].bind, lambda identity: 1 / 0
    with pytest.raises(ZeroDivisionError):
        record.register(store, books)  # interrupted between the files
    books[1].bind = bind
    assert record.register(store, books) == START
    kept = store.identity
    assert (kept.mode, kept.campaign) == ("registered", "abc")
    feed = feeds.Feed(store, contracts(world), world, world.clock)
    runner = record.Runner(feed, world.history(), *books)
    world.hour = START + 5
    runner.tick()
    before = books[0].load()
    assert record.register(store, books) == START  # again, with a record in the folder
    runner = record.Runner(feed, world.history(), *books)
    world.hour += 1
    runner.tick()
    assert runner.view()["base"]["status"] == "running" and runner.view()["mode"] == "registered"
    assert books[0].load()["hour"] == before["hour"] + 1 and store.identity == kept
    with pytest.raises(SystemExit, match="holds a registered"):
        record.connect(store, books, trial(contracts(world)))
    # a ledger that was lost is not quietly started again
    with pytest.raises(SystemExit, match="small ledger does not belong"):
        record.register(store, (books[0], record.Book(":memory:", "small")))


def test_files_of_different_records_do_not_run_together(world, tmp_path):
    for name in ("one", "two"):
        (tmp_path / name).mkdir()
        Setup(world, tmp_path / name, name).at(START + 3)
    one, two = (Setup(world, tmp_path / n, n) for n in ("one", "two"))
    for store, base, reference in (
        (one.store, two.base, one.small),
        (one.store, one.base, two.small),
        (two.store, one.base, one.small),
        (one.store, record.Book(tmp_path / "one/s.sqlite", "base"), one.small),
    ):
        feed = feeds.Feed(store, one.listed, world, world.clock)
        with pytest.raises(SystemExit, match="does not belong|stands in the place"):
            record.Runner(feed, one.history, base, reference)
    one.restart()  # its own files still work


def test_the_listings_of_a_record_are_fixed(world):
    run = Setup(world)
    for change in ({"id": 999}, {"launch_ms": 5}):
        other = [dataclasses.replace(run.listed[0], **change), *run.listed[1:]]
        with pytest.raises(SystemExit, match="not the listings"):
            run.restart(other)


def test_a_trial_never_uses_the_official_folder(monkeypatch, tmp_path):
    monkeypatch.setattr(record, "ROOT", tmp_path)
    folder = tmp_path / "data/d121-record"
    for words in ([], ["--folder", str(folder)], ["--folder", f"{folder}/../d121-record"]):
        monkeypatch.setattr(sys, "argv", ["x", "run", "--trial", "2026-12-28", *words])
        with pytest.raises(SystemExit, match="own --folder"):
            record.main()
    assert not folder.exists()


def test_changed_weights_are_not_accepted(world):
    run = Setup(world)
    run.at(START + 9)
    with run.store.db:
        run.store.db.execute("update base set body = '[0.1, 0, 0, 0]' where hour = ?", (START + 3,))
    assert "came out changed" in run.at(START + 10)["collecting"]["reason"]


# --- listings -------------------------------------------------------------------------------


def relaunched(w):
    w.launches["BTCUSDT"] = -10


def renumbered(w):
    w.ids["BTCUSDT"] = 999


def unknown(w):
    w.unlisted = {"BTCUSDT"}


@pytest.mark.parametrize("spoil", [relaunched, renumbered, unknown])
def test_a_monday_needs_the_registered_listing_of_everything(world, spoil):
    f = feed(world)
    spoil(world)
    world.hour = START
    f.begin()
    f.observe()
    assert not f.store.one("select 1 from schedule where symbol = 'BTCUSDT' and hour = ?", START)
    with pytest.raises(rules.Hold, match="another listing|no record"):
        f.collect_week(START)
    assert not f.store.one("select 1 from bars")  # checked before anything is fetched
    for work in (f.bars, f.settlements):
        with pytest.raises(rules.Hold, match="another listing|no record"):
            work("BTCUSDT", START - 5)
    with pytest.raises(feeds.Later, match="BTCUSDT"):
        f.collect_limits(START)
    for table in ("bars", "funding", "limits"):
        assert not f.store.one(f"select 1 from {table} where symbol = 'BTCUSDT'")
    assert f.store.one("select count(*) from limits")[0] == len(COINS) - 1


def test_a_week_with_all_its_bars_still_needs_the_listing(world):
    f = feed(world)
    world.hour = START
    f.begin()
    f.collect_week(START)
    relaunched(world)
    world.hour += 1
    f.begin()
    with pytest.raises(rules.Hold, match="another listing"):
        f.collect_week(START)


@pytest.mark.parametrize("spoil", ["launches", "ids"])
def test_a_relisting_during_a_long_absence_leaves_no_trace(world, spoil):
    run = Setup(world)
    run.at(START + 60)
    kept = run.store.one("select max(hour) from bars where symbol = ?", GONE)[0]
    # it ended while the runner was off and came back under the same symbol
    world.ended = {}
    getattr(world, spoil)[GONE] = ENDED + 20
    run.restart()
    view = run.at(ENDED + 60)
    assert "another listing" in view["collecting"]["reason"]
    assert view["base"]["settled"] == feeds.stamp(kept + 1)
    assert run.store.one("select max(hour) from bars where symbol = ?", GONE)[0] == kept
    assert run.store.one("select max(hour) from schedule where symbol = ?", GONE)[0] <= START + 60
    assert run.store.one("select max(hour) from funding where symbol = ?", GONE)[0] <= START + 60
    assert run.feed.end(GONE) is None


def test_a_relisting_is_seen_in_the_next_hour_without_a_restart(world):
    f = feed(world)
    f.bars("BTCUSDT", SEEN - 3)
    world.hour += 1
    relaunched(world)
    f.begin()
    with pytest.raises(rules.Hold, match="another listing"):
        f.bars("BTCUSDT", SEEN - 3)
    assert f.store.one("select max(hour) from bars")[0] == SEEN - 1


def test_the_record_that_proves_an_end_is_the_registered_listing(world):
    f = feed(world)
    world.hour = ENDED + 2
    f.begin()
    f.refresh_notices()
    f.read_listings()
    f.listing(GONE)  # right a moment ago
    world.launches[GONE] = -10
    with pytest.raises(feeds.Later, match="no closed record"):
        f.bars(GONE, ENDED - 5)
    assert f.end(GONE) is None and not f.store.one("select 1 from bars")


def test_fetusdt_is_the_listing_of_december(world):
    fet = next(c for c in feeds.load_contracts(record.CONTRACTS) if c.symbol == "FETUSDT")
    assert (fet.id, fet.launch_ms, fet.end_ms) == (267, 1_796_378_835_000, 0)
    now = {"symbolId": 267, "launchTime": "1796378835000"}
    assert feeds.matches(fet, now)
    assert not feeds.matches(fet, now | {"launchTime": "1796378835001"})
    assert not feeds.matches(fet, now | {"symbolId": 74})
    # 720 hours before the first possible Monday it was already trading
    monday = record.monday_after(1_798_416_000_000)
    assert feeds.hour_of(fet.launch_ms) <= monday + 168 - rules.WINDOW


# --- bars -----------------------------------------------------------------------------------


def feed(market):
    out = feeds.Feed(feeds.Store(":memory:"), contracts(market), market, market.clock)
    out.begin()
    return out


def test_only_closed_and_final_bars_are_kept(world):
    f = feed(world)
    f.bars("BTCUSDT", SEEN - 3)
    kept = f.store.db.execute("select hour from bars").fetchall()
    assert kept == [(SEEN - 3,), (SEEN - 2,), (SEEN - 1,)]
    assert f.bar("BTCUSDT", SEEN) is not None and f.bar("BTCUSDT", SEEN + 1) is None
    world.hour += 1
    world.close[SEEN, 0] *= 1.001  # the next open does not agree yet
    f.begin()
    with pytest.raises(feeds.Later, match="not final"):
        f.bars("BTCUSDT", SEEN - 3)
    assert f.bar("BTCUSDT", SEEN) is None


def test_the_bar_before_a_hole_is_not_final_and_kept_values_never_change(world):
    f = feed(world)
    world.missing = {("BTCUSDT", SEEN - 2)}
    f.bars("BTCUSDT", SEEN - 4)
    kept = f.store.db.execute("select hour from bars").fetchall()
    assert kept == [(SEEN - 4,), (SEEN - 1,)]  # SEEN - 3 has no successor
    with pytest.raises(rules.Hold, match="another value"):
        f.store.add("bars", 2, [("BTCUSDT", SEEN - 1, 1, 1, 1, 1, 1)])


# --- ends -----------------------------------------------------------------------------------


def test_an_end_needs_notice_record_and_last_bar(world):
    world.hour = ENDED + 2
    f = feed(world)
    f.bars(GONE, ENDED - 5)
    assert f.end(GONE) is None and f.bar(GONE, ENDED) is None  # no notice read yet
    f.refresh_notices()
    f.bars(GONE, ENDED - 5)
    assert f.end(GONE) == ENDED and f.delisted(GONE, ENDED) and not f.delisted(GONE, ENDED - 1)
    assert f.bar(GONE, ENDED - 1) and f.bar(GONE, ENDED) is None
    kinds = f.store.db.execute("select kind, count(*) from documents group by kind").fetchall()
    assert kinds == [("notice", 1), ("page", 1)]


def spoil_time(w):
    w.notices = [w.notice(GONE, ENDED + 1, ENDED - 48)]


def spoil_bar(w):
    w.missing = {(GONE, ENDED - 1)}


def spoil_listing(w):
    w.ids = w.ids | {GONE: 999}


def spoil_correction(w):
    w.notices.append(
        w.notice(GONE, ENDED + 24, ENDED - 20, "Update on Delisting of the Perpetual Contract")
    )


def spoil_product(w):
    w.notices = [w.notice(GONE, ENDED, ENDED - 48, "Delisting of Spot Trading Pair")]
    w.notices[0]["description"] = w.notices[0]["description"].replace("Perpetual Contract", "pair")


@pytest.mark.parametrize(
    "spoil", [spoil_time, spoil_bar, spoil_listing, spoil_correction, spoil_product]
)
def test_a_contradicted_end_is_not_an_end(world, spoil):
    f = feed(world)  # registered with the right listing
    spoil(world)
    world.hour = ENDED + 2
    f.begin()
    f.refresh_notices()
    try:
        f.bars(GONE, ENDED - 5)
    except rules.Hold:
        pass
    assert f.end(GONE) is None and not f.delisted(GONE, ENDED)


def test_a_missing_page_is_noted_but_the_notice_is_enough(world):
    world.hour, world.pages_fail = ENDED + 2, True
    f = feed(world)
    f.refresh_notices()
    f.bars(GONE, ENDED - 5)
    assert f.store.one("select end_ms, page from ends") == (feeds.ORIGIN + ENDED * HOUR, "")


def test_a_contract_that_ended_after_the_decision_still_counts_for_it(world):
    """A corrected contract list can name an end that lies after a Monday."""
    run = Setup(world)
    run.at(START + 5)
    world.hour, late = ENDED + 9, Setup(world)
    listed = [
        dataclasses.replace(c, end_ms=feeds.ORIGIN + ENDED * HOUR, evidence="notice")
        if c.symbol == GONE
        else c
        for c in contracts(world)
    ]
    late.restart(listed)
    assert late.at(ENDED + 9)["planning"] is None
    query = "select body from weeks"
    assert late.store.one(query) == run.store.one(query)


def test_an_announced_end_changes_nothing_before_it_takes_effect(world):
    world.hour = ENDED - 1
    f = feed(world)
    f.refresh_notices()
    f.bars(GONE, ENDED - 5)
    assert f.end(GONE) is None and f.bar(GONE, ENDED - 1)
    world.hour = ENDED
    world.alive = lambda s: True  # the exchange has not closed the record yet
    f.begin()
    with pytest.raises(feeds.Later, match="no closed record"):
        f.bars(GONE, ENDED - 5)


def test_reading_notices():
    def n(title, text=""):
        return {"title": title, "description": text}

    title = "Delisting  of  AGIUSDT Perpetual   Contract"
    assert feeds.names(n(title), "AGIUSDT") and not feeds.names(n(title), "GIUSDT")
    assert not feeds.names(n("Bybit to Delist 2 Trading Pair(s)", "AGIUSDT"), "AGIUSDT")
    assert not feeds.names(n("Delisting of AGIUSDT Inverse Perpetual Contract"), "AGIUSDT")
    at = 1_798_192_800_000  # 2026-12-25 10:00
    assert feeds.moments("at Dec 25, 2026, 10:00AM UTC.") == {at}
    assert feeds.moments("on December 25, 2026, 10AM UTC and Dec 25, 2026, 12:30 AM UTC") == {
        at,
        at - 34_200_000,
    }


# --- settlements ----------------------------------------------------------------------------


def test_a_missing_settlement_needs_proof(world):
    f, due = feed(world), (SEEN // 8 + 1) * 8
    world.hour = due
    world.no_rate = {("BTCUSDT", due), ("C01USDT", due + 1), ("C01USDT", due + 2)}
    f.begin()
    f.observe()
    f.settlements("BTCUSDT", SEEN)
    assert f.funding("BTCUSDT", due - 1) is None  # the next one was seen to be later
    with pytest.raises(feeds.Later, match="no proof"):
        f.funding("BTCUSDT", due)
    world.hour = due + 5
    f.begin()
    f.observe()
    f.settlements("C01USDT", due)
    assert f.funding("C01USDT", due + 3) is not None
    for hour in (due + 1, due + 2):  # evenly missing: gaps alone would look like a new pace
        with pytest.raises(feeds.Later):
            f.funding("C01USDT", hour)


def test_a_hole_before_later_settlements_is_asked_for_again(world):
    f = feed(world)
    world.hour = START + 24
    world.no_rate = {("BTCUSDT", START + 8)}
    f.begin()
    f.observe()
    f.settlements("BTCUSDT", START)
    query = "select hour from funding where hour >= ? order by hour"
    assert f.store.db.execute(query, (START,)).fetchall() == [
        (START,),
        (START + 16,),
        (START + 24,),
    ]
    world.no_rate = set()
    f.settlements("BTCUSDT", START)
    assert [h for (h,) in f.store.db.execute(query, (START,))] == [START + 8 * i for i in range(4)]
    f.settlements("BTCUSDT", START)
    world.calls.clear()
    world.hour = START + 25
    f.begin()
    f.settlements("BTCUSDT", START)
    assert len([c for c in world.calls if "funding" in c]) == 1  # nothing old is in doubt


@pytest.mark.parametrize("coin", ["BTCUSDT", "C01USDT", GONE])
def test_a_filled_hole_gives_the_same_record(world, coin):
    steady, run = Setup(world), Setup(world)
    for hour in (START, START + 1, START + 40, START + 60):
        steady.at(hour)
    run.at(START)
    run.at(START + 1)
    assert coin == "BTCUSDT" or coin in run.runner.held() | set(
        run.runner.week(START + 1)["weights"]
    )
    world.no_rate = {(coin, START + 8), (coin, START + 24)}
    view = run.at(START + 40)  # off since START + 1, and later rows arrive first
    assert view["base"]["settled"] <= feeds.stamp(START + 8) and view["base"]["problem"]
    run.restart()
    world.no_rate = {(coin, START + 24)}
    view = run.at(START + 41)
    # D needs every rate of its coins before the next target, R only up to the boundary
    known = START + 2 if coin == "BTCUSDT" else START + 8
    assert feeds.stamp(known) <= view["base"]["settled"] < feeds.stamp(START + 24)
    world.no_rate = set()
    assert run.at(START + 60)["base"]["status"] == "running"
    for name in ("base", "small"):
        assert run.rows(name) == steady.rows(name)
        assert getattr(run, name).load() == getattr(steady, name).load()


def test_a_changed_pace_while_away_is_not_guessed(world, monkeypatch):
    f, due = feed(world), (SEEN // 8 + 1) * 8
    monkeypatch.setitem(EVERY, "BTCUSDT", 4)
    world.hour, world.no_rate = due + 6, {("BTCUSDT", due + 4)}
    f.begin()
    f.observe()
    f.settlements("BTCUSDT", SEEN)
    with pytest.raises(feeds.Later):
        f.funding("BTCUSDT", due + 4)


# --- registration ---------------------------------------------------------------------------


def test_start_is_strictly_after_the_moment():
    monday = feeds.ORIGIN + START * HOUR
    assert record.monday_after(monday - 1) == START
    assert record.monday_after(monday) == START + 168


def test_the_merge_fixes_the_start_and_a_correction_keeps_it(tmp_path, monkeypatch):
    def git(*words, at="2026-12-30T00:00:00+00:00"):
        env = {
            "GIT_COMMITTER_DATE": at,
            "GIT_AUTHOR_DATE": at,
            "PATH": __import__("os").environ["PATH"],
        }
        words = ("-c", "user.name=t", "-c", "user.email=t@example.com", *words)
        subprocess.run(
            ["git", "-C", str(tmp_path), *words], check=True, capture_output=True, env=env
        )

    def write(text):
        for name in record.FROZEN:
            path = tmp_path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        git("add", ".")

    monkeypatch.setattr(record, "ROOT", tmp_path)
    store, books = feeds.Store(":memory:"), [record.Book(":memory:", r) for r in ("base", "small")]
    git("init", "-b", "main")
    git("commit", "--allow-empty", "-m", "first")
    git("checkout", "-b", "work")
    write("one")
    git("commit", "-m", "tool")  # Wednesday
    git("update-ref", "refs/remotes/origin/main", "main")
    with pytest.raises(SystemExit, match="not on origin/main"):
        record.register(store, books)
    git("checkout", "main")
    git("merge", "--no-ff", "work", "-m", "merge", at="2027-01-04T00:00:00+00:00")  # a Monday
    git("update-ref", "refs/remotes/origin/main", "main")
    start = record.register(store, books)
    assert feeds.stamp(start) == "2027-01-11T00:00Z" and record.register(store, books) == start
    (tmp_path / record.FROZEN[0]).write_text("two")
    with pytest.raises(SystemExit, match="not the registered version"):
        record.register(store, books)
    git("commit", "-am", "fix", at="2027-02-01T12:00:00+00:00")
    git("update-ref", "refs/remotes/origin/main", "main")
    assert record.register(store, books) == start
    assert store.one("select count(*) from campaign") == (2,)
    # a rebuild in another folder finds the first merge too, even if the file is added once more
    git("rm", "tools/d121_record.py")
    git("commit", "-m", "gone", at="2027-02-02T12:00:00+00:00")
    write("three")
    git("commit", "-m", "back", at="2027-02-03T12:00:00+00:00")
    git("update-ref", "refs/remotes/origin/main", "main")
    again, two = feeds.Store(":memory:"), [record.Book(":memory:", r) for r in ("base", "small")]
    assert record.register(again, two) == start
    assert again.identity.campaign == store.identity.campaign
    assert again.identity.key != store.identity.key


def test_the_contract_list_covers_the_symbols():
    listed = feeds.load_contracts(record.CONTRACTS)
    path = record.REPORTS / "D121-exploration/symbols.txt"
    assert [c.symbol for c in listed] == path.read_text(encoding="utf-8").split()
    assert all(
        bool(c.end_ms) == bool(c.evidence) and bool(c.end_ms) != bool(c.every) for c in listed
    )
