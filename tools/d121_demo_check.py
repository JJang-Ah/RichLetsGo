"""The commands of the demo check (docs/tasks/M2-22e-pr3.md). Each step needs its own approval.

handover   note how the services were set at first, and compare with now; changes nothing
read       step 1: only looks; its transport cannot send anything else
play 1|2   step 2: small fixed orders on the demo account (d121_demo_play)
pause, unpause, absent, finish, test-alerts   for the running bundle
report     tables from what was kept; asks nobody
"""

import argparse
import asyncio
import json
import os
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from contextlib import closing
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import aiohttp
import d121_demo_play as play
import d121_feed as feeds
import d121_live as live
import d121_live_bybit as bybit
import d121_live_guard as guard
import d121_live_run as run

from richletsgo.exchange.bybit.rest import AiohttpTransport
from richletsgo.exchange.bybit.streams import AiohttpSockets
from richletsgo.exchange.contracts import ExchangeError

CORE = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT")
MINUTE = 60_000
LINE = 30 * MINUTE  # the clock, the looks and the stream are watched for this long
OFTEN = 5_000  # between two questions for a rate that is not published yet
SELDOM = 20_000
TIMES = 3  # settlements of each contract
SLOW = 10 * MINUTE  # not a limit of the check: the effect on the desk is looked at again
OWN = "check.json"
UNSAVED = 10  # rounds in a row that could not be kept


@dataclass(frozen=True)
class Settings:
    account: str
    telegram_chat: int | None
    data: Path
    trader_db: Path  # only read
    trader_journal: Path  # only read
    trader: guard.Trader
    status: Path  # of the registered record, only read


def read_settings(path: Path) -> Settings:
    names = {"account", "telegram_chat", "data", "trader_db", "trader_journal", "trader", "status"}
    body = run.exactly(json.loads(path.read_text("utf-8")), names, "configuration")
    account, chat = body["account"], body["telegram_chat"]
    if not (isinstance(account, str) and account.isdigit()):
        raise SystemExit("configuration: the account's number is missing")
    if chat is not None and type(chat) is not int:
        raise SystemExit("configuration: telegram_chat is a whole number or null")
    at = {
        k: path.resolve().parent / body[k]
        for k in ("data", "trader_db", "trader_journal", "status")
    }
    return Settings(account, chat, trader=read_trader(body["trader"]), **at)


def read_trader(body: Any) -> guard.Trader:
    """The label of the Trader's file and the outside fills it is known to hold."""
    body = run.exactly(body, {"account", "fills"}, "configuration: trader")
    names, fills = {"execution", "order", "symbol", "quantity", "price", "at"}, []
    try:
        for row in body["fills"]:
            row = run.exactly(row, names, "configuration: trader: fills")
            texts = [row[k] for k in ("execution", "order", "symbol", "quantity", "price")]
            if any(not isinstance(x, str) or not x for x in texts) or type(row["at"]) is not int:
                raise ValueError
            fills.append(guard.Outside(*texts[:3], Decimal(texts[3]), Decimal(texts[4]), row["at"]))
        known = frozenset(fills)
        if len(known) != len(fills) or not isinstance(body["account"], str):
            raise ValueError
    except (ValueError, TypeError, ArithmeticError):
        raise SystemExit("configuration: trader is not complete") from None
    return guard.Trader(body["account"], known)


def unfinished_trader(settings: Settings) -> str:
    return guard.left_open(settings.trader_db, settings.trader_journal, settings.trader)


def write(path: Path, body: Any) -> None:
    """Whole or not at all."""
    fresh = path.with_suffix(".new")
    fresh.write_text(json.dumps(body, ensure_ascii=False, indent=1), "utf-8")
    os.replace(fresh, path)


def clean(folder: Path, exchange: bybit.Exchange) -> bool:
    """Says only yes or no, and which files, never what was looked for."""
    credential = exchange.rest.credential
    found = guard.holding(folder, [credential.key.reveal(), credential.secret.reveal()])
    print("the key or its secret in the kept files:", ", ".join(found) if found else "none")
    return not found


# --- the services ---------------------------------------------------------------------------


def handover(settings: Settings) -> bool:
    """H1 and B7: what was there before, written once, and what is there now."""
    path, now = settings.data / "services.json", dict[str, dict[str, Any]]()
    for name in guard.SERVICES:
        try:
            now[name] = asdict(guard.service(name))
        except OSError:
            raise SystemExit(f"the state of {name} cannot be read") from None
    if not path.exists():
        write(path, now)
        print("noted as the state to come back to:")
    before = json.loads(path.read_text("utf-8"))
    for name, was in before.items():
        print(f"{name}: at first {was}, now {now.get(name)}")
    print("open work of the Trader:", unfinished_trader(settings) or "none")
    print("ready for the check:", guard.others() or guard.programs() or "yes")
    return bool(before == now)


# --- step 1 ---------------------------------------------------------------------------------


def identity(who: Mapping[str, Any], account: str) -> dict[str, Any]:
    """The only parts of this answer that are ever kept. It also repeats the key."""
    rights = who.get("permissions")
    rights = rights if isinstance(rights, dict) else {}
    wallet, trade = rights.get("Wallet", "missing"), rights.get("ContractTrade")
    reads, ends = who.get("readOnly"), str(who.get("expiredAt", ""))
    try:
        ends = datetime.fromisoformat(ends).strftime("%Y-%m-%d")
    except ValueError:
        ends = "not stated"
    return {
        "same_account": str(who.get("userID")) == account,
        "read_only": reads if type(reads) is int else "missing",
        "wallet": wallet if wallet == "missing" else "empty" if wallet == [] else "has rights",
        "may": [r for r in ("Order", "Position") if isinstance(trade, list) and r in trade],
        "expires": ends,
        "result": bybit.identity(who, account),
    }


@dataclass
class Reader:
    """Kept after every step, so that a restart goes on where it was."""

    exchange: bybit.Exchange
    keep: play.Keep
    ears: play.Ears
    sockets: play.Cuttable
    folder: Path
    kept: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        path = self.folder / OWN
        self.kept = json.loads(path.read_text("utf-8")) if path.exists() else {}
        rows = self.kept.setdefault("settlements", {})
        now = self.exchange.now()
        for name in [n for n, r in rows.items() if "first" not in r and r["at"] <= now]:
            self.kept.setdefault("missed", []).append(name)  # nobody saw when it was published
            del rows[name]
        self.line: dict[str, Any] = {}
        self.minute = self.planned = self.unsaved = 0

    def save(self) -> None:
        """Windows refuses for a moment while another program looks at the file."""
        try:
            write(self.folder / OWN, self.kept)
            self.unsaved = 0
        except PermissionError:
            self.unsaved += 1
            if self.unsaved > UNSAVED:
                raise

    @property
    def over(self) -> bool:
        rows = self.kept["settlements"].values()
        whole = len(rows) == TIMES * len(CORE) and all("again" in r for r in rows)
        return bool(self.kept.get("stopped")) or (whole and "line" in self.kept)

    def stop(self, text: str) -> None:
        self.kept["stopped"] = text

    async def first(self) -> None:
        """R1 to R5. A step that failed before is done again; a changed rate stays a stop."""
        self.kept.pop("stopped", None)
        if not self.kept.get("line", {"good": True})["good"]:
            self.kept.setdefault("lines_failed", []).append(self.kept.pop("line"))
        changed = [n for n, r in self.kept["settlements"].items() if not again_same(r)]
        if changed:
            return self.stop(f"R9: {', '.join(changed)} was changed later")
        exchange, now = self.exchange, self.exchange.now()
        await exchange.check_clock()
        reply = await exchange.rest.call("GET", "/v5/user/query-api", {})
        if isinstance(reply, ExchangeError):
            return self.stop("R1: the demo address does not answer about the key")
        who = self.kept["identity"] = identity(reply["result"], exchange.account)
        if who["result"] != bybit.PROVEN:
            return self.stop(f"R2: {who['result']}")
        try:
            look = await exchange.look(now)
            self.kept["account"] = {
                "one_way": look.holdings.one_way, "isolated": look.isolated,
                "positions": len(look.holdings.positions), "orders": await exchange.count_orders(),
                "free_margin_is_stated": look.holdings.available is not None,
            }  # fmt: skip
            if "contracts" not in self.kept:
                await self._contracts()
        except bybit.Unclear as problem:
            return self.stop(f"R3 to R5: {problem}")
        good = {"one_way": True, "isolated": True, "positions": 0, "orders": 0}
        wrong = [k for k, v in good.items() if self.kept["account"][k] != v]
        if wrong:
            self.stop(f"R3: {', '.join(wrong)}")
        elif not self.kept["account"]["free_margin_is_stated"]:
            self.stop("R4: the free margin cannot be read")
        elif len(self.kept["contracts"]["chosen"]) < 2:
            self.stop("R5: no two contracts fit")

    async def _contracts(self) -> None:
        """R5: every registered contract that still trades, and the two for step 2."""
        exchange, everything = self.exchange, {"category": "linear"}
        rows = await exchange._rows("/v5/market/instruments-info", everything, 1000, public=True)
        answer = await exchange._ask("/v5/market/tickers", everything, public=True)
        products = {r["symbol"]: r for r in rows}
        prices = {r["symbol"]: r for r in answer["result"]["list"]}
        table = list[dict[str, Any]]()
        for symbol, known in exchange.listed.items():
            if known.end_ms:
                continue
            row, ticker = products.get(symbol), prices.get(symbol)
            if row is None or ticker is None:
                table.append({"symbol": symbol, "why": "not listed any more"})
                continue
            try:
                found = bybit.contract_of(row, known, None, play.LEVERAGE)
                price, turnover = (bybit.number(ticker[k]) for k in ("lastPrice", "turnover24h"))
                plan = bybit.schedule_of(ticker, exchange.now())
            except bybit.BROKEN as problem:
                table.append({"symbol": symbol, "why": f"unreadable: {bybit.why(problem)}"})
                continue
            spec = found.spec
            table.append(
                {  # what is left empty in `why` fits
                    "symbol": symbol, "why": play.unfit(found, price, plan[2] if plan else None),
                    "same": feeds.matches(known, row), "step_usdt": f"{spec.step * price:.4f}",
                    "smallest_usdt": f"{spec.minimum * price:.4f}", "order_usdt": f"{spec.notional:f}",
                    "tick_share": f"{found.tick / price:.6f}", "turnover": f"{turnover:.0f}",
                }
            )  # fmt: skip
        fit = [r for r in table if not r["why"]]
        fit.sort(key=lambda r: -Decimal(r["turnover"]))
        self.kept["contracts"] = {"table": table, "chosen": [r["symbol"] for r in fit[:2]]}

    async def step(self) -> int:
        """One round. The answer is how long to wait for the next one, in ms."""
        now = self.exchange.now()
        if now - self.minute >= MINUTE:
            self.minute = now
            await self.exchange.check_clock()
            if "line" not in self.kept:
                await self._line()
        if self.keep.leaked:
            self.stop(f"an answer of {self.keep.leaked} had a field that sounds secret")
        if now - self.planned >= SELDOM:
            self.planned = now
            for symbol in CORE:
                await self._plan(symbol)
        for name, row in self.kept["settlements"].items():
            await self._settled(name, row)
        self.save()
        waiting = any("first" not in r and r["at"] <= now for r in self._rows())
        return OFTEN if waiting else SELDOM

    def _rows(self) -> list[dict[str, Any]]:
        return list(self.kept["settlements"].values())

    async def _line(self) -> None:
        """R6 and R7. It has to be seen without a break, so a restart begins it again."""
        now, seen, up = self.exchange.now(), self.line, self.ears.up
        if not seen:
            seen |= {"begun": now, "looks": 0, "failed": [], "offset_ms": 0}
        begun = self.exchange.rest.clock.now()
        try:
            await self.exchange.look(now)
            seen["looks"] += 1
        except bybit.Unclear as problem:
            seen["failed"].append(str(problem))
        took = int((self.exchange.rest.clock.now() - begun).total_seconds() * 1000)
        seen["slowest_look_ms"] = max(seen.get("slowest_look_ms", 0), took)
        offset = abs(self.exchange.rest.clock_offset_ms)
        seen["offset_ms"] = max(seen["offset_ms"], offset)
        if not self.exchange.in_time:
            seen["failed"].append("the clock")
        if "cut" not in seen:
            seen["up_before"] = up
            if up and now - seen["begun"] >= LINE // 2:
                seen["cut"] = now
                self.sockets.cut(play.CUT)
        elif not up:
            seen["down_seen"] = True
        elif seen.get("down_seen"):
            seen["up_again"] = True
        if now - seen["begun"] >= LINE:
            good = seen.get("up_again") and seen["up_before"] and not seen["failed"]
            self.kept["line"] = {**seen, "good": bool(good)}
            self.kept["slowest_ms"] = dict(self.keep.slowest)
            if not good:
                self.stop("R6 or R7: a look, the clock or the stream has failed")

    async def _plan(self, symbol: str) -> None:
        try:
            plan = await self.exchange.schedule(symbol)
        except bybit.Unclear:
            self.kept["plan_errors"] = self.kept.get("plan_errors", 0) + 1
            return
        if plan is None:
            return
        seen, coming, every = plan
        mine = {n: r for n, r in self.kept["settlements"].items() if r["symbol"] == symbol}
        name, now = f"{symbol}@{coming}", self.exchange.now()
        for row in mine.values():
            if row["at"] <= now and coming != row["at"] and "after" not in row:
                row["after"] = {"seen": seen, "next": coming, "every_ms": every}
        if name in mine:
            mine[name]["before"] = {"seen": seen, "every_ms": every}
        elif len(mine) < TIMES and coming > now:
            first = {"seen": seen, "every_ms": every}
            row = {"symbol": symbol, "at": coming, "before": first, "errors": 0}
            self.kept["settlements"][name] = row

    async def _settled(self, name: str, row: dict[str, Any]) -> None:
        """R8, and R9 a day after it was published."""
        now = self.exchange.now()
        if now < row["at"] or "again" in row:
            return
        if "first" in row and now < row["first"] + live.DAY:
            return
        try:
            found = await self.exchange.rate(row["symbol"], row["at"])
        except bybit.Unclear as problem:
            row["errors"] += 1
            row["last_error"] = {"at": now, "what": str(problem)}
            found = None
        else:
            if found is None and "first" not in row:
                row["unpublished"] = now
        if found is None:
            if now >= row.get("first", row["at"]) + 2 * live.DAY:
                self.stop(f"R8 or R9: {name} cannot be read")
            return
        value = {"rate": str(found[0]), "mark": str(found[1])}
        if "first" not in row:
            row |= {"first": self.exchange.now(), **value}
        else:
            same = value == {k: row[k] for k in value}
            row["again"] = {"at": now, "same": same, **value}
            if not same:
                self.stop(f"R9: {name} was changed later")


def again_same(row: Mapping[str, Any]) -> bool:
    return bool(row.get("again", {"same": True})["same"])


async def reading(settings: Settings, folder: Path) -> None:
    async with aiohttp.ClientSession() as session:
        clock = run.Clock()
        inner = AiohttpTransport(session)
        keep = play.Keep(inner, folder, lambda: int(clock.now().timestamp() * 1000), post=False)
        exchange = run.connect(settings.account, keep)
        keep.now = exchange.now
        sockets = play.Cuttable(AiohttpSockets(session), exchange.now)
        ears = play.Ears(exchange.rest, keep)
        reader = Reader(exchange, keep, ears, sockets, folder)
        try:
            await reader.first()
            reader.save()
            async with asyncio.TaskGroup() as group:
                stream = group.create_task(run.listen(ears, sockets))
                while not reader.over:
                    await asyncio.sleep(await reader.step() / 1000)
                stream.cancel()
            write(folder / OWN, reader.kept)
        finally:
            clean(settings.data, exchange)
        print(reader.kept.get("stopped") or "everything of step 1 was seen")


# --- step 2 ---------------------------------------------------------------------------------


def opened(settings: Settings, folder: Path) -> tuple[run.Config, run.Store]:
    bundle = int(folder.name.split("-")[1])
    chat, status = settings.telegram_chat, settings.status
    config = play.config(settings.account, chat, status, folder, bundle)
    return config, run.Store(folder / "desk.sqlite", config.account, f"check-{bundle}")


def bundles(settings: Settings) -> list[Path]:
    found = settings.data.glob("play-*")
    return sorted(p for p in found if (p / "desk.sqlite").exists())


def unfinished(settings: Settings) -> Path | None:
    """The bundle that still holds the account. A new one never begins beside it."""
    for folder in bundles(settings):
        _, store = opened(settings, folder)
        with closing(store.db):
            kept = store.load()
        if kept is not None and not kept[1].emptied:
            return folder
    return None


async def playing(settings: Settings, folder: Path, pair: tuple[str, str] | None) -> None:
    """`pair` begins a bundle. Without it, one goes on with everything that was fixed."""
    config, store = opened(settings, folder)
    async with aiohttp.ClientSession() as session:
        clock = run.Clock()
        inner = AiohttpTransport(session)
        keep = play.Keep(inner, folder, lambda: int(clock.now().timestamp() * 1000), post=True)
        exchange = run.connect(config.account, keep)
        keep.now = exchange.now
        await exchange.check_clock()
        if pair is not None:
            plan = await play.prepare(
                config, store, exchange, int(folder.name.split("-")[1]), *pair
            )
            print("the first hour:", feeds.stamp(plan.h0))
        sockets = play.Cuttable(AiohttpSockets(session), exchange.now)
        ears = play.Ears(exchange.rest, keep)
        player = play.Player(config, store, exchange, ears, keep, sockets.cut)
        if not clean(settings.data, exchange):
            player.halt("a kept file holds the key or its secret")
        try:
            await run.drive(player, session, sockets)
        finally:
            clean(settings.data, exchange)
        print("the account is empty; this bundle:", player.plan.over)


def start_play(settings: Settings, bundle: int, a: str, b: str) -> None:
    folder, pair = unfinished(settings), None
    if folder is not None:
        config, store = opened(settings, folder)
        with closing(store.db):
            plan = play.load_plan(store)
        if plan is None or plan.bundle != bundle or (a or plan.a, b or plan.b) != (plan.a, plan.b):
            raise SystemExit(f"{folder.name} is not finished and was begun with other choices")
    else:
        if not (settings.data / "services.json").exists():
            raise SystemExit("note the state of the services first: handover")
        left = unfinished_trader(settings)
        if left:
            raise SystemExit(f"the Trader has not finished: {left}")
        if not a or not b:
            raise SystemExit("name the two contracts that step 1 has chosen: --a SYMBOL --b SYMBOL")
        pair = a, b
        folder = settings.data / f"play-{bundle}-{datetime.now(UTC):%Y%m%dT%H%M%S}"
        folder.mkdir()
    asyncio.run(playing(settings, folder, pair))


# --- the report -----------------------------------------------------------------------------


def table(head: Sequence[str], rows: Sequence[Sequence[object]]) -> Iterator[str]:
    yield f"| {' | '.join(head)} |"
    yield "|" + "---|" * len(head)
    for row in rows:
        yield f"| {' | '.join(str(x).replace('|', '/') for x in row)} |"


def moment(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, UTC).strftime("%m-%d %H:%M:%S")


def report_read(kept: Mapping[str, Any]) -> Iterator[str]:
    yield "## 1단계: 조회\n"
    rows = list(kept["settlements"].values())
    done = not kept.get("stopped") and "line" in kept and len(rows) == TIMES * len(CORE)
    done = done and all("again" in r for r in rows)
    yield f"- 결과: {kept.get('stopped') or ('모두 확인함' if done else '아직 끝나지 않음')}"
    for name in ("identity", "account", "line"):
        yield f"- {name}: `{json.dumps(kept.get(name), ensure_ascii=False)}`"
    contracts = kept.get("contracts")
    if contracts:
        reasons = Counter(r["why"] or "fits" for r in contracts["table"])
        yield f"- 고른 계약: {', '.join(contracts['chosen'])}\n"
        yield from table(("계약 조건", "수"), reasons.most_common())
    yield ""
    late, lines = 0, []
    for r in sorted(rows, key=lambda r: (r["at"], r["symbol"])):
        took = r["first"] - r["at"] if "first" in r else None
        late += took is not None and took >= SLOW
        unknown, after = r.get("unpublished"), r.get("after")
        lines.append(
            (
                r["symbol"], moment(r["at"]), r["before"]["every_ms"] // live.HOUR,
                f"{(after['seen'] - r['at']) / 1000:.0f}초" if after else "-",
                f"{(unknown - r['at']) / 1000:.0f}초" if unknown else "-",
                f"{took / 1000:.0f}초" if took is not None else "-", r["errors"],
                {True: "같음", False: "다름", None: "-"}[r.get("again", {}).get("same")],
            )
        )  # fmt: skip
    head = ("계약", "정산(UTC)", "간격(시간)", "일정이 바뀜", "마지막 미공표", "값을 얻음")
    yield from table((*head, "조회 오류", "24시간 뒤"), lines)
    yield f"\n10분 이상 걸린 정산: {late}건. 보지 못해 뺀 정산: {len(kept.get('missed', []))}건."


def report_play(folder: Path, store: run.Store) -> Iterator[str]:
    kept, plan = store.load(), play.load_plan(store)
    yield f"## 2단계: {folder.name}\n"
    if kept is None or plan is None:
        yield "시작하지 못했다."
        return
    state, link = kept
    over = plan.over or f"진행 중 ({plan.now.name})"
    yield f"- 계약 A {plan.a}, B {plan.b}. 첫 정시 {feeds.stamp(plan.h0)}. 결과: **{over}**"
    yield f"- 계정 반환 확인: {'끝남' if link.emptied else '아직'}"
    counts = dict(store.db.execute("select test, count(*) from alerts group by test").fetchall())
    yield f"- 알림: 실제 {counts.get(0, 0)}건, 시험 {counts.get(1, 0)}건\n"
    shown = []
    for step in plan.done:
        seen = json.loads(json.dumps(step["seen"]))
        for part in seen.values():
            if isinstance(part, dict):
                part.pop("ids", None)  # the numbers of the exchange stay on this PC
        shown.append((step["step"], moment(step["at"]), f"`{json.dumps(seen)}`"))
    yield from table(("항목", "통과(UTC)", "본 것"), shown)
    yield ""
    asked = "select id, at, symbol, quantity, kind, last, answer from sent order by at"
    rows, ids = [], dict[str, int]()
    for name, at, symbol, quantity, kind, last, answer in store.db.execute(asked):
        ids[name] = len(ids) + 1
        fills = [f for f in state.journal.fills.values() if f.order == name]
        size = sum((abs(f.quantity) for f in fills), Decimal(0))
        cost = sum((abs(f.quantity) * f.price for f in fills), Decimal(0))
        fee = sum((f.fee for f in fills), Decimal(0))
        delay = [plan.facts.get("listed", {}).get(f.id) for f in fills]
        late = max((d for d in delay if d is not None), default="-")
        rows.append(
            (
                ids[name], moment(at), symbol, quantity, kind, answer, last or "-",
                f"{cost / size:f}"[:12] if size else "-", f"{fee / cost:.6f}" if cost else "-", late,
            )
        )  # fmt: skip
    head = ("번호", "시각(UTC)", "계약", "수량", "종류", "답", "판단 때 시세", "평균 체결가")
    yield from table((*head, "수수료율", "목록 지연(ms)"), rows)


def report(settings: Settings) -> str:
    out = ["# D121 데모 점검 기록\n", "계정 번호, 거래소의 주문 번호와 잔고는 넣지 않았다.\n"]
    path = settings.data / "read" / OWN
    if path.exists():
        out += report_read(json.loads(path.read_text("utf-8")))
    for folder in bundles(settings):
        _, store = opened(settings, folder)
        with closing(store.db):
            out += ["", *report_play(folder, store)]
    text = "\n".join(out) + "\n"
    if settings.account in text:
        raise SystemExit("the account's number would be in the report")
    return text


def main(words: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    p.add_argument("command", choices=["handover", "read", "play", "report", *run.WISHES])
    p.add_argument("what", nargs="?", default="", help="play: 1 or 2; absent: the order's number")
    p.add_argument("--config", type=Path, required=True)
    p.add_argument("--a", default="", help="play: contract A")
    p.add_argument("--b", default="", help="play: contract B")
    p.add_argument("--confirm", default="", help="for absent and finish")
    a = p.parse_args(words)
    settings = read_settings(a.config)
    settings.data.mkdir(parents=True, exist_ok=True)
    if a.command == "report":
        path = settings.data / "report.md"
        path.write_text(report(settings), "utf-8", newline="\n")
        print("written to", path)
    elif a.command == "handover":
        handover(settings)
    elif a.command in run.WISHES:
        folder = unfinished(settings)
        if folder is None:
            raise SystemExit("no bundle is open")
        config, store = opened(settings, folder)
        with closing(store.db):
            run.leave(config, store, a.command, a.what, a.confirm)
    elif a.command == "read":
        with guard.only(), guard.quiet():  # the Trader may go on: this step only looks
            folder = settings.data / "read"
            folder.mkdir(exist_ok=True)
            asyncio.run(reading(settings, folder))
    else:
        if a.what not in ("1", "2"):
            raise SystemExit("play 1 or play 2")
        with guard.only(), run.alone(settings.data), guard.quiet():
            run.undisturbed()
            start_play(settings, int(a.what), a.a, a.b)


if __name__ == "__main__":
    main()
