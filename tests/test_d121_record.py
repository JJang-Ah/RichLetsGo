"""The D121 forward record against a pretend exchange. No network and no real prices."""

import dataclasses
import json
import subprocess
import sys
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
            alive = self.alive(s)
            out.append(
                {
                    "symbol": s,
                    "symbolId": self.ids[s],
                    "status": "Trading" if alive else "Closed",
                    "launchTime": str(feeds.ORIGIN),
                    "fundingInterval": EVERY.get(s, 8) * 60,
                    "deliveryTime": "0" if alive else str(feeds.ORIGIN + self.ended[s] * HOUR),
                    "lotSizeFilter": {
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
    # a short history, and a rule that trades often enough to be tested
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


class Setup:
    """Stores that survive while the runner is started again."""

    def __init__(self, market):
        self.market, self.history = market, market.history()
        self.store = feeds.Store(":memory:")
        self.base, self.small = record.Book(":memory:"), record.Book(":memory:")
        self.restart()

    def restart(self):
        self.feed = feeds.Feed(self.store, contracts(self.market), self.market, self.market.clock)
        self.runner = record.Runner(self.feed, self.history, START, self.base, self.small)

    def at(self, hour):
        self.market.hour = hour
        self.runner.tick()
        return self.runner.view()

    def rows(self, name):
        book = getattr(self, name)
        return book.db.execute(
            "select hour, stage, body from hours order by hour, stage"
        ).fetchall()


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

    # 22a's own calculation, from complete arrays instead of the feed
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
    stored = [
        json.loads(b) for (b,) in steady.store.db.execute("select body from weeks order by hour")
    ]
    for week, kept in zip(weeks, stored, strict=True):
        assert week == {k: kept[k] for k in week}
    assert GONE in weeks[0]["weights"] and GONE in stored[1]["excluded"]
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
    run = Setup(world)
    run.at(START)
    with run.store.db:
        run.store.db.execute("delete from limits where symbol = ?", (GONE,))
    view = run.at(START + 30)
    assert view["base"]["status"] == "running" and view["base"]["settled"] == feeds.stamp(
        START + 30
    )
    assert "no contract limits" in view["small"]["problem"]["reason"]
    assert view["small"]["settled"] == feeds.stamp(START + 1)


def test_changed_weights_are_not_accepted(world):
    run = Setup(world)
    run.at(START + 9)
    with run.store.db:
        run.store.db.execute("update base set body = '[0.1, 0, 0, 0]' where hour = ?", (START + 3,))
    assert "came out changed" in run.at(START + 10)["collecting"]["reason"]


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
    late.feed = feeds.Feed(late.store, listed, world, world.clock)
    late.runner = record.Runner(late.feed, late.history, START, late.base, late.small)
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
    store = feeds.Store(":memory:")
    git("init", "-b", "main")
    git("commit", "--allow-empty", "-m", "first")
    git("checkout", "-b", "work")
    write("one")
    git("commit", "-m", "tool")  # Wednesday
    git("update-ref", "refs/remotes/origin/main", "main")
    with pytest.raises(SystemExit, match="not on origin/main"):
        record.register(store)
    git("checkout", "main")
    git("merge", "--no-ff", "work", "-m", "merge", at="2027-01-04T00:00:00+00:00")  # a Monday
    git("update-ref", "refs/remotes/origin/main", "main")
    start = record.register(store)
    assert feeds.stamp(start) == "2027-01-11T00:00Z" and record.register(store) == start
    (tmp_path / record.FROZEN[0]).write_text("two")
    with pytest.raises(SystemExit, match="not the registered version"):
        record.register(store)
    git("commit", "-am", "fix", at="2027-02-01T12:00:00+00:00")
    git("update-ref", "refs/remotes/origin/main", "main")
    assert record.register(store) == start
    assert store.one("select count(*) from campaign") == (2,)


def test_the_contract_list_covers_the_symbols():
    listed = feeds.load_contracts(record.CONTRACTS)
    path = record.REPORTS / "D121-exploration/symbols.txt"
    assert [c.symbol for c in listed] == path.read_text(encoding="utf-8").split()
    assert all(
        bool(c.end_ms) == bool(c.evidence) and bool(c.end_ms) != bool(c.every) for c in listed
    )
