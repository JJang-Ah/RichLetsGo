"""The commands of the demo check, on an invented exchange (M2-22e, PR 3)."""

import asyncio
import json
import sys
from datetime import UTC, datetime
from decimal import Decimal as D
from pathlib import Path

import pytest

pytest.importorskip("numpy")
from test_d121_demo_play import A, B, Stage, World, wait
from test_d121_live_demo import (
    MONDAY,
    UID,
    ApiCredential,
    ManualClock,
    RestClient,
    Secret,
    bybit,
    feeds,
    guard,
    live,
    loop,  # noqa: F401
    offline,  # noqa: F401
    run,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
try:
    import d121_demo_check as check
    import d121_demo_play as play
finally:
    sys.path.pop(0)

QUERY = "/v5/user/query-api"


class Market(World):
    """All listings at once, and rates that are published only some time after their moment."""

    def __init__(self, clock):
        super().__init__(clock)
        self.key, self.secret = "PLAIN-KEY-77", "PLAIN-SECRET-88"
        names = (*check.CORE, A, B, "OLDUSDT", "BIGUSDT", "NEWUSDT")
        self.price = {n: D(20) for n in names} | {"BIGUSDT": D(900), "BTCUSDT": D(90_000)}
        self.leverage = dict.fromkeys(names, D(2))
        self.listing = {n: (i, 1000) for i, n in enumerate(names, 1)}
        self.turnover = {n: 100 + i for i, n in enumerate(names)}
        self.late = 60_000

    def market_instruments_info(self, p):
        if "symbol" in p:
            return super().market_instruments_info(p)
        rows = [super(Market, self).market_instruments_info({"symbol": n}) for n in self.listing]
        return self.whole(rows)

    def market_tickers(self, p):
        if "symbol" in p:
            return super().market_tickers(p)
        rows = [super(Market, self).market_tickers({"symbol": n}) for n in self.price]
        out = self.whole(rows)
        return {"list": [r | {"turnover24h": str(self.turnover[r["symbol"]])} for r in out["list"]]}

    @staticmethod
    def whole(parts):
        return {"list": [p["list"][0] for p in parts]}

    def market_funding_history(self, p):
        at = int(p["endTime"])
        self.rates.setdefault((p["symbol"], at), D("0.0001"))
        return {"list": []} if self.now() < at + self.late else super().market_funding_history(p)


class Look:
    """Step 1 with a clock that the test turns."""

    def __init__(self, folder):
        self.folder = folder / "read"
        self.folder.mkdir()
        self.clock = ManualClock(datetime.fromtimestamp(0, UTC))
        self.set(live.hour_ms(MONDAY + 9) + 5 * 60_000)
        self.fake = Market(self.clock)
        self.start()

    def set(self, ms):
        self.clock.set(datetime.fromtimestamp(ms / 1000, UTC))

    def start(self):
        keep = play.Keep(self.fake, self.folder, self.fake.now, False)
        key, secret = Secret(self.fake.key), Secret(self.fake.secret)
        credential = ApiCredential(key, secret, self.clock.now())
        rest = RestClient(bybit.settings(), credential, self.clock, keep, None)
        known = {
            s: feeds.Contract(s, i, at, 9 if s == "OLDUSDT" else 0, "", 8, 0, 0)
            for s, (i, at) in self.fake.listing.items()
            if s != "NEWUSDT"
        }
        self.exchange = bybit.Exchange(rest, str(UID), known)
        self.away = 0
        ears = play.Ears(rest, keep)
        ears.up = True
        cut = play.Cuttable(None, self.fake.now)
        self.reader = check.Reader(self.exchange, keep, ears, cut, self.folder)
        wait(self.reader.first())
        self.reader.save()

    @property
    def kept(self):
        return json.loads((self.folder / check.OWN).read_text("utf-8"))

    def go(self, length, fast=False):
        """Rounds for this long. `fast` leaves out the hours in which nothing can happen."""
        end = self.fake.now() + length
        while self.fake.now() < end and not self.reader.over:
            self.reader.ears.up = self.fake.now() >= self.reader.sockets.until
            pause = wait(self.reader.step())
            now, hour = self.fake.now(), live.hour_ms(1) - live.hour_ms(0)
            near = now % (8 * hour) < 40 * 60_000 or now % (8 * hour) > 8 * hour - 60_000
            quiet = fast and "line" in self.reader.kept and not near
            self.set(now + (59_000 if quiet else pause))


# --- step 1 ---------------------------------------------------------------------------------


def test_step_one_sees_everything_and_changes_nothing(tmp_path):
    s = Look(tmp_path)
    s.go(48 * live.HOUR, fast=True)
    kept, rows = s.kept, list(s.kept["settlements"].values())
    assert s.reader.over and not kept.get("stopped") and kept["line"]["good"]
    assert len(rows) == 12 and all(r["again"]["same"] for r in rows)
    assert {r["symbol"] for r in rows} == set(check.CORE)
    for r in rows:
        assert 60_000 <= r["first"] - r["at"] <= 90_000 and r["unpublished"] < r["first"]
        assert r["before"]["seen"] <= r["at"] < r["after"]["seen"]
        assert r["after"]["next"] == r["at"] + 8 * live.HOUR and not r["errors"]
        assert r["again"]["at"] >= r["first"] + live.DAY
    assert {m for m, *_ in s.fake.asked} == {"GET"}
    assert guard.holding(tmp_path, [s.fake.key, s.fake.secret, *s.fake.signed[:50]]) == []
    text = "\n".join(check.report_read(kept))
    assert "모두 확인함" in text and "10분 이상 걸린 정산: 0건" in text
    before = len(s.fake.asked)
    s.start()
    assert s.reader.over and len(s.fake.asked) > before  # the account is looked at again


def test_the_two_contracts_are_the_most_traded_ones_that_fit(tmp_path):
    s = Look(tmp_path)
    found = {r["symbol"]: r["why"] for r in s.kept["contracts"]["table"]}
    assert "OLDUSDT" not in found and "NEWUSDT" not in found  # ended, and never registered
    assert found["BIGUSDT"] == found["BTCUSDT"] == "one step of the quantity"
    fit = sorted((n for n, why in found.items() if not why), key=lambda n: -s.fake.turnover[n])
    assert s.kept["contracts"]["chosen"] == fit[:2] == [B, A]


@pytest.mark.parametrize(
    "change, word",
    [
        (lambda f: f.faults.update({QUERY: 10003}), "R1"),
        (lambda f: setattr(f, "uid", 9), "R2: foreign"),
        (lambda f: setattr(f, "wallet_rights", ["AccountTransfer"]), "R2: foreign"),
        (lambda f: f.rights.update({"Wallet": None}), "R2: vague"),
        (lambda f: setattr(f, "mode", "REGULAR_MARGIN"), "R3: isolated"),
        (lambda f: f.trade(A, D(1), "app"), "R3: positions"),
        (lambda f: f.faults.update({"/v5/position/list": "lost"}), "R3 to R5"),
        (lambda f: f.price.update(dict.fromkeys(f.price, D(900))), "R5"),
    ],
)
def test_step_one_stops_at_what_does_not_fit(tmp_path, monkeypatch, change, word):
    real = Market.__init__

    def init(self, clock):
        real(self, clock)
        change(self)

    monkeypatch.setattr(Market, "__init__", init)
    s = Look(tmp_path)
    assert word in s.kept["stopped"] and s.reader.over


def test_a_missing_part_of_the_margin_stops_it(tmp_path, monkeypatch):
    real = Market.account_wallet_balance

    def answer(self, p):
        out = real(self, p)
        del out["list"][0]["coin"][0]["bonus"]
        return out

    monkeypatch.setattr(Market, "account_wallet_balance", answer)
    assert Look(tmp_path).kept["stopped"].startswith("R4")


def test_of_the_identity_only_named_parts_are_kept(tmp_path):
    s = Look(tmp_path)
    kept = s.kept["identity"]
    assert kept == {
        "same_account": True, "read_only": 0, "wallet": "empty", "may": ["Order", "Position"],
        "expires": "not stated", "result": "proven",
    }  # fmt: skip
    odd = {"userID": UID, "apiKey": "PLAIN", "expiredAt": "PLAIN", "permissions": "PLAIN"}
    odd |= {"readOnly": "PLAIN", "note": "PLAIN"}
    assert "PLAIN" not in json.dumps(check.identity(odd, str(UID)))
    dated = check.identity({"expiredAt": "2027-03-01T00:00:00Z"}, str(UID))
    assert dated["expires"] == "2027-03-01" and dated["wallet"] == "missing"


@pytest.mark.parametrize("kind", ["look", "clock", "stays away", "never up"])
def test_a_line_that_fails_is_seen_again_from_the_start(tmp_path, kind):
    s = Look(tmp_path)
    if kind == "look":
        s.fake.faults["/v5/account/info"] = ["lost"]
    elif kind == "clock":
        s.fake.faults["/v5/market/time"] = ["lost"]
    elif kind == "stays away":
        s.reader.sockets.cut = lambda _: setattr(s.reader.sockets, "until", 1 << 60)
    else:
        s.reader.sockets.until = 1 << 60
    s.go(40 * 60_000)
    assert "R6 or R7" in s.kept["stopped"] and not s.kept["line"]["good"]
    s.start()
    assert "line" not in s.kept and len(s.kept["lines_failed"]) == 1 and not s.reader.over
    s.go(40 * 60_000)
    assert s.kept["line"]["good"] and not s.kept.get("stopped")


def to_settlement(s, late):
    s.fake.late = late
    s.reader.kept["line"] = {"good": True}
    s.set(live.hour_ms(MONDAY + 16) - 60_000)
    s.go(90_000)


def test_unpublished_and_unreadable_are_kept_apart(tmp_path):
    s = Look(tmp_path)
    to_settlement(s, 15 * 60_000)
    s.fake.faults["/v5/market/funding/history"] = ["lost"] * 4
    s.go(16 * 60_000)
    rows = [r for r in s.kept["settlements"].values() if "first" in r]
    assert len(rows) == 4 and [r["errors"] for r in rows] == [1] * 4
    assert all(r["unpublished"] >= r["at"] + 14 * 60_000 for r in rows)
    assert "10분 이상 걸린 정산: 4건" in "\n".join(check.report_read(s.kept))


def test_a_settlement_that_nobody_watched_does_not_count(tmp_path):
    s = Look(tmp_path)
    to_settlement(s, 5 * 60_000)
    assert len(s.kept["settlements"]) == 8
    s.set(s.fake.now() + 20 * 60_000)
    s.start()
    assert len(s.kept["missed"]) == 4 and len(s.kept["settlements"]) == 4
    s.go(60_000)
    assert all(r["at"] > s.fake.now() for r in s.kept["settlements"].values())


def test_a_rate_that_changes_later_stays_a_stop(tmp_path):
    s = Look(tmp_path)
    to_settlement(s, 0)
    s.go(60_000)
    s.fake.rates = {k: v * 2 for k, v in s.fake.rates.items()}
    s.set(s.fake.now() + live.DAY)
    s.go(60_000)
    assert "R9" in s.kept["stopped"]
    s.start()
    assert "R9" in s.kept["stopped"] and s.reader.over


def test_a_rate_that_never_comes_ends_it(tmp_path):
    s = Look(tmp_path)
    to_settlement(s, 1 << 50)
    s.set(s.fake.now() + 2 * live.DAY)
    s.go(60_000)
    assert "cannot be read" in s.kept["stopped"]


def test_a_file_that_is_busy_for_a_moment_ends_nothing(tmp_path, monkeypatch):
    s, real, count = Look(tmp_path), check.os.replace, []

    def replace(*names):
        count.append(1)
        if len(count) <= busy:
            raise PermissionError
        real(*names)

    monkeypatch.setattr(check.os, "replace", replace)
    busy = 3
    s.go(4 * 20_000)
    assert len(count) == 4 and s.reader.unsaved == 0
    busy = 1 << 30
    with pytest.raises(PermissionError):
        s.go(20 * 20_000)
    assert len(count) == 4 + check.UNSAVED + 1


def test_a_secret_field_stops_step_one(tmp_path):
    s = Look(tmp_path)
    s.reader.keep.leaked = "x"
    s.go(1000)
    assert "sounds secret" in s.kept["stopped"]


# --- the commands ---------------------------------------------------------------------------


NOTED = dict(execution="e", order="o", symbol="BTCUSDT", quantity="-3", price="5", at=7)


def settings(folder, **change):
    body = dict(
        account=str(UID), telegram_chat=None, data="data", trader_db="t", trader_journal="j",
        trader={"account": "demo-account", "fills": [NOTED]}, status="paper.json",
    )  # fmt: skip
    path = folder / "check-config.json"
    path.write_text(json.dumps(body | change), "utf-8")
    return path


@pytest.mark.parametrize(
    "change",
    [
        {"account": 5},
        {"account": "x"},
        {"telegram_chat": "5"},
        {"more": 1},
        {"trader": {"account": "demo-account"}},
        {"trader": {"account": 5, "fills": []}},
        {"trader": {"account": "demo-account", "fills": [NOTED, NOTED]}},
        {"trader": {"account": "demo-account", "fills": [NOTED | {"order": ""}]}},
        {"trader": {"account": "demo-account", "fills": [NOTED | {"quantity": "x"}]}},
        {"trader": {"account": "demo-account", "fills": [NOTED | {"quantity": -3}]}},
        {"trader": {"account": "demo-account", "fills": [NOTED | {"at": "7"}]}},
        {"trader": {"account": "demo-account", "fills": [{"order": "o"}]}},
    ],
)
def test_the_configuration_has_exactly_its_values(tmp_path, change):
    with pytest.raises(SystemExit):
        check.read_settings(settings(tmp_path, **change))


@pytest.fixture
def services(monkeypatch):
    now = dict.fromkeys(guard.SERVICES, guard.Service(4, "automatic"))
    monkeypatch.setattr(guard, "service", lambda name: now[name])
    monkeypatch.setattr(guard, "programs", lambda: "")
    monkeypatch.setattr(guard, "free", lambda port: True)
    monkeypatch.setattr(guard, "left_open", lambda *_: "")
    return now


def test_the_first_state_of_the_services_is_written_once(tmp_path, services, capsys):
    path = settings(tmp_path)
    check.main(["handover", "--config", str(path)])
    kept = (tmp_path / "data/services.json").read_text("utf-8")
    assert "automatic" in kept and "not stopped" in capsys.readouterr().out
    for name in guard.SERVICES:
        services[name] = guard.Service(1, "disabled")
    check.main(["handover", "--config", str(path)])
    assert (tmp_path / "data/services.json").read_text("utf-8") == kept
    assert "ready for the check: yes" in capsys.readouterr().out


class Bench:
    """`play` as it is called, with the invented exchange and a desk that only runs some looks."""

    def __init__(self, folder, monkeypatch, services):
        self.folder, self.path, self.rounds = folder, settings(folder), 8
        for name in guard.SERVICES:
            services[name] = guard.Service(1, "disabled")
        self.clock = ManualClock(datetime.now(UTC))
        self.fake = Market(self.clock)
        self.players, self.end = [], None
        monkeypatch.setattr(run, "Clock", lambda: self.clock)
        monkeypatch.setattr(run, "connect", self.connect)
        monkeypatch.setattr(run, "drive", self.drive)
        monkeypatch.setattr(check, "AiohttpTransport", lambda session: self.fake)

    def connect(self, account, transport):
        key, secret = Secret(self.fake.key), Secret(self.fake.secret)
        credential = ApiCredential(key, secret, self.clock.now())
        rest = RestClient(bybit.settings(), credential, self.clock, transport, None)
        known = {s: feeds.Contract(s, *self.fake.listing[s], 0, "", 8, 0, 0) for s in (A, B)}
        return bybit.Exchange(rest, account, known)

    async def drive(self, player, session, sockets):
        self.players.append(player)
        player.watcher.up = True
        for _ in range(self.rounds):
            at = self.clock.now()
            (self.folder / "paper.json").write_text(json.dumps({"at": at.isoformat()}), "utf-8")
            await player.tick()
            if self.end:
                self.end(player)
            self.clock.set(datetime.fromtimestamp(at.timestamp() + 1, UTC))

    def __call__(self, *words):
        check.main([*words, "--config", str(self.path)])

    @property
    def folders(self):
        return sorted((self.folder / "data").glob("play-*"))


@pytest.fixture
def bench(tmp_path, monkeypatch, services):
    return Bench(tmp_path, monkeypatch, services)


def test_a_bundle_begins_once_and_goes_on_with_what_was_fixed(bench, capsys):
    with pytest.raises(SystemExit, match="handover"):
        bench("play", "1", "--a", A, "--b", B)
    bench("handover")
    with pytest.raises(SystemExit, match="name the two"):
        bench("play", "1")
    bench("play", "1", "--a", A, "--b", B)
    (folder,) = bench.folders
    first = bench.players[0].plan
    assert (first.a, first.b, first.bundle) == (A, B, 1)
    bench.fake.price[A] = D(30)
    bench("play", "1")
    fixed = [json.dumps(play.asdict(p.plan) | {"facts": 0}) for p in bench.players]
    assert bench.folders == [folder] and fixed[0] == fixed[1]
    for words in (("play", "2"), ("play", "1", "--a", B), ("play", "3"), ("play",)):
        with pytest.raises(SystemExit):
            bench(*words)
    assert bench.folders == [folder] and "kept files: none" in capsys.readouterr().out


def test_play_needs_the_account_for_itself(bench, monkeypatch, services):
    bench("handover")
    words = ("play", "1", "--a", A, "--b", B)
    services[guard.SERVICES[0]] = guard.Service(1, "automatic")
    with pytest.raises(SystemExit, match="handed over"):
        bench(*words)
    services[guard.SERVICES[0]] = guard.Service(1, "disabled")
    monkeypatch.setattr(guard, "left_open", lambda *_: "1 orders")
    with pytest.raises(SystemExit, match="1 orders"):
        bench(*words)
    monkeypatch.setattr(guard, "left_open", lambda *_: "")
    with guard.only(), pytest.raises(SystemExit, match="another program"):
        bench(*words)
    assert not bench.folders and not bench.fake.asked
    bench.fake.uid = 9
    with pytest.raises(SystemExit, match="does not belong"):
        bench(*words)
    bench.fake.uid = UID
    assert len(bench.folders) == 1 and check.unfinished(check.read_settings(bench.path)) is None


def test_a_kept_secret_stops_the_bundle(bench, capsys):
    bench("handover")
    bench("play", "1", "--a", A, "--b", B)
    (bench.folder / "data/stray.txt").write_text("x PLAIN-SECRET-88 y", "utf-8")
    bench("play", "1")
    out = capsys.readouterr()
    assert "stopped" in bench.players[-1].plan.over and "stray.txt" in out.out
    assert "PLAIN" not in out.out + out.err


def test_the_secrets_are_looked_for_even_when_it_ends_badly(bench, capsys):
    bench("handover")

    def fail(player):
        raise RuntimeError("PLAIN detail")

    bench.end = fail
    with pytest.raises(SystemExit):
        bench("play", "1", "--a", A, "--b", B)
    out = capsys.readouterr()
    assert "kept files: none" in out.out and "RuntimeError" in out.err
    assert "PLAIN" not in out.out + out.err


def test_wishes_reach_the_open_bundle_and_a_finished_one_is_left_alone(bench, capsys):
    with pytest.raises(SystemExit, match="no bundle"):
        bench("pause")
    bench("handover")
    bench("play", "1", "--a", A, "--b", B)
    bench("pause")
    with pytest.raises(SystemExit) as shown:
        bench("finish")
    token, asked = str(shown.value).split()[-1], []

    def ask(player):
        asked.append(1)
        if len(asked) == 3:  # the running program has compared the account by now
            bench("finish", "--confirm", token)

    bench.end, bench.rounds = ask, 40
    bench("play", "1")
    assert bench.players[-1].link.emptied
    with pytest.raises(SystemExit, match="no bundle"):
        bench("pause")
    with pytest.raises(SystemExit, match="name the two"):
        bench("play", "1")  # the next one begins anew, in its own folder


def test_the_report_leaves_out_what_belongs_to_the_account(tmp_path, monkeypatch, services):
    where = tmp_path / "data"
    where.mkdir()
    monkeypatch.setattr(check, "bundles", lambda settings: [where / "play-2-X"])
    s = Stage(where, 2, name="play-2-X")
    s.tick(14)
    for symbol in (A, B):
        s.fake.price[symbol] = D("19.89")
        s.fake.fire(symbol, D("19.89"))
    s.tick(5)
    s.next()
    s.later(live.WINDOW)
    s.tick(3)
    assert s.plan.done[0]["seen"][A]["ids"]
    s.store.alert(1, live.Alert("[시험]", True), True)
    found = check.read_settings(settings(tmp_path))
    text = check.report(found)
    assert "play-2-X" in text and "시험 1건" in text and "결과: **passed**" in text
    assert '"ids"' not in text and '"locked_until"' in text
    assert "| 1 |" in text and "0.001000" in text
    names = [i for o in s.fake.orders.values() for i in (o["orderId"], o["orderLinkId"]) if i]
    assert str(UID) not in text and not any(f" {n} " in text or f'"{n}"' in text for n in names)
    check.main(["report", "--config", str(tmp_path / "check-config.json")])
    assert (where / "report.md").read_text("utf-8") == text


def test_step_one_may_run_beside_the_trader_but_not_beside_the_desk(bench, monkeypatch, services):
    seen = []

    async def reading(settings, folder):
        seen.append(folder)

    monkeypatch.setattr(check, "reading", reading)
    services[guard.SERVICES[0]] = guard.Service(4, "automatic")
    bench("read")
    assert seen == [bench.folder / "data" / "read"]
    with guard.only(), pytest.raises(SystemExit):
        bench("read")


def test_step_one_from_its_command_to_its_end(bench, monkeypatch, capsys):
    """The parts around the reader: the stream beside it, its end and the last search."""
    heard, naps = [], []

    async def listen(ears, sockets):
        ears.up = True
        heard.append(sockets)
        try:
            await asyncio.Event().wait()
        finally:
            heard.append("over")

    async def step(self):
        assert self.keep.post is False
        naps.append(1)
        if len(naps) == 3:
            self.stop("enough")
        await asyncio.sleep(0)
        return 0

    monkeypatch.setattr(run, "listen", listen)
    monkeypatch.setattr(check.Reader, "step", step)
    bench.fake.uid = 9
    bench("read")
    assert not naps and "R2" in capsys.readouterr().out
    bench.fake.uid = UID
    bench("read")
    out, kept = capsys.readouterr().out, bench.folder / "data/read" / check.OWN
    assert len(naps) == 3 and heard[-1] == "over" and "enough" in out
    assert "kept files: none" in out and "enough" in kept.read_text("utf-8")
    assert {m for m, *_ in bench.fake.asked} == {"GET"}
