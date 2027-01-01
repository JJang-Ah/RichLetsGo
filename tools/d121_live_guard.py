"""One program on the demo account, and nothing secret in what is written (M2-22e, PR 3).

The demo account also belongs to the Trader. Before this desk sends anything, the Trader and its
Watchdog have to be stopped and unable to start by themselves. Services are only read here, never
changed. What cannot be read counts as a reason to stop, never as a good answer.
"""

import ctypes
import json
import socket
import sqlite3
import subprocess
import sys
import traceback
import winreg
from collections.abc import Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from richletsgo.domain import Qty, parse_order_link_id
from richletsgo.portfolio.models import StrategyBook
from richletsgo.storage.codec import decode, milliseconds
from richletsgo.storage.contracts import FillRecord
from richletsgo.storage.schema import VERSION

# Fixed here: neither a folder, a worktree nor a setting can lead to a second lock.
LOCK = "Global\\RichLetsGo-bybit-demo-account"
SERVICES = ("RichLetsGo-Trader", "RichLetsGo-Watchdog")
PORT = 8766  # the Trader's control address
PROGRAMS = ("richletsgo.app", "richletsgo_watchdog")
LOOK = 10_000  # ms between two looks at the services
STOPPED, DISABLED = 1, "disabled"
STARTS = {2: "automatic", 3: "manual", 4: DISABLED}
# A row here is enough to stop, even an old one: the demo Trader has never sent an order. In the
# second group it counts while the Trader marks it as open.
ANY_ROW = (
    "portfolio_actions",
    "protection_recoveries",
    "protective_operations",
    "unallocated_funding",
)
OPEN_ROW = ("orders", "close_intents", "episodes")
# What the Trader writes down in normal running and never clears. Everything else in its recovery
# records, known or not, belongs to an order, a stop or a repair and is not passed over.
HISTORY = frozenset(
    {
        "boundary_checkpoint",
        "boundary_input",
        "boundary_output",
        "command_identity",
        "config_version",
        "daily_strategy_baseline",
        "equity_tracker",
        "live_trade_ledger",
        "notification",
        "pause_revision",
        "pauses",
        "position_delta",
        "position_snapshot",
        "reconciliation",
        "resume_record",
        "strategy_state",
        "telegram_batch",
        "telegram_cursor",
        "trader",
    }
)
ENDED = ("completed", "rejected", "interrupted")  # a command that the Trader no longer works on
ALREADY_EXISTS = 183


# --- one program ----------------------------------------------------------------------------


@contextmanager
def only(name: str = "") -> Iterator[None]:
    """One program on this PC for the account. Windows lets go when it ends in any way."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.restype = ctypes.c_void_p
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel.CreateMutexW(None, False, name or LOCK)
    taken = ctypes.get_last_error() == ALREADY_EXISTS
    if not handle or taken:
        if handle:
            kernel.CloseHandle(handle)
        raise SystemExit("another program already uses the demo account")
    try:
        yield
    finally:
        kernel.CloseHandle(handle)


@dataclass(frozen=True)
class Service:
    state: int  # 1 is stopped, 4 is running
    start: str


def service(name: str) -> Service:
    """What Windows says about a service. Asking needs no special rights and changes nothing."""
    with winreg.OpenKey(
        winreg.HKEY_LOCAL_MACHINE, rf"SYSTEM\CurrentControlSet\Services\{name}"
    ) as key:
        start = STARTS.get(winreg.QueryValueEx(key, "Start")[0], "unknown")
        try:
            late = winreg.QueryValueEx(key, "DelayedAutostart")[0]
        except FileNotFoundError:
            late = 0
        start += " (delayed)" if late and start == STARTS[2] else ""
    return Service(state(name), start)


def state(name: str) -> int:
    api = ctypes.WinDLL("advapi32", use_last_error=True)
    for call in (api.OpenSCManagerW, api.OpenServiceW):
        call.restype = ctypes.c_void_p
    api.OpenServiceW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_ulong]
    api.QueryServiceStatus.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    api.CloseServiceHandle.argtypes = [ctypes.c_void_p]
    manager = api.OpenSCManagerW(None, None, 0x0001)  # connect
    if not manager:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        found = api.OpenServiceW(manager, name, 0x0004)  # query the status
        if not found:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            status = (ctypes.c_ulong * 7)()
            if not api.QueryServiceStatus(found, status):
                raise ctypes.WinError(ctypes.get_last_error())
            return int(status[1])
        finally:
            api.CloseServiceHandle(found)
    finally:
        api.CloseServiceHandle(manager)


def free(port: int) -> bool:
    """Whether nobody listens there. Asked without a connection, which nobody would notice."""
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
        return True


def others() -> str:
    """Why the Trader may use this account now or soon. Empty when that is ruled out."""
    for name in SERVICES:
        try:
            found = service(name)
        except OSError:
            return f"the state of {name} cannot be read"
        if found.state != STOPPED:
            return f"{name} is not stopped"
        if found.start != DISABLED:
            return f"{name} can start by itself"
    return "" if free(PORT) else "the Trader's port is in use"


def programs() -> str:
    """A Trader that somebody started by hand, outside the services. Asked at the start only."""
    try:
        lines = command_lines()
    except (OSError, ValueError, subprocess.SubprocessError):
        return "the running programs cannot be read"
    if not lines or any(not line for line in lines):
        return "a running Python program cannot be identified"
    if any(name in line for line in lines for name in PROGRAMS):
        return "a Trader or a Watchdog is running outside its service"
    return ""


def command_lines() -> list[str]:
    ask = (
        "ConvertTo-Json -Compress @(Get-CimInstance Win32_Process -Filter \"Name like 'python%'\""
        " | ForEach-Object { [string]$_.CommandLine })"
    )
    done = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", ask],
        capture_output=True, stdin=subprocess.DEVNULL, timeout=60, check=True,
    )  # fmt: skip
    lines = json.loads(done.stdout.decode(errors="replace"))
    if not isinstance(lines, list) or any(not isinstance(line, str) for line in lines):
        raise ValueError("no list of programs")
    return lines


@dataclass(frozen=True)
class Outside:
    """One fill that was never the Trader's own, as it was noted before the handover."""

    execution: str
    order: str
    symbol: str
    quantity: Decimal  # signed
    price: Decimal
    at: int  # ms


@dataclass(frozen=True)
class Trader:
    """What its file has to say about itself. Kept only in the local configuration."""

    account: str  # the label in the file, not the exchange's number
    fills: frozenset[Outside]


def left_open(database: Path, journal: Path, expected: Trader) -> str:
    """Why the stopped Trader is not finished, from its own files. They are only read.

    The answer names kinds and numbers, never an order or a fill. Empty means: nothing is open and
    the fills without an owner are exactly the expected ones.
    """
    try:
        with closing(
            sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True, timeout=1)
        ) as db:
            db.execute("begin")  # one moment for all questions
            found = _unfinished(db, expected)
    except sqlite3.Error:
        return "the Trader's file cannot be read"
    except (ValueError, TypeError, KeyError, AttributeError, ArithmeticError):
        return "the Trader's file cannot be understood"
    try:
        # Written when the database could not be: a request may be known only there.
        names = [p for p in journal.iterdir() if p.is_file()]
        if any(p.stat().st_size or not p.name.startswith("journal-") for p in names):
            found.append("records in the protection journal")
    except OSError:
        found.append("the protection journal cannot be read")
    return ", ".join(found)


def _unfinished(db: sqlite3.Connection, expected: Trader) -> list[str]:
    def count(table: str, where: str = "") -> int:
        return int(db.execute(f"select count(*) from {table} {where}").fetchone()[0])

    about = dict(db.execute("select key, value from meta"))
    versions = db.execute("select max(version) from schema_version").fetchone()
    if versions != (VERSION,):
        return ["another version of the Trader's file"]
    if about.get("environment") != "demo" or about.get("account_id") != expected.account:
        return ["the file of another account"]
    counts = {t: count(t) for t in ANY_ROW} | {t: count(t, "where active = 1") for t in OPEN_ROW}
    for table, kind in (("positions", Qty), ("books", StrategyBook)):
        rows = [decode(p) for (p,) in db.execute(f"select payload from {table}")]
        if any(type(row) is not kind for row in rows):
            raise TypeError(table)
        counts[table] = sum(bool(x.value if type(x) is Qty else x.qty) for x in rows)
    found = [f"{n} {t}" for t, n in counts.items() if n]

    odd: dict[str, int] = {}
    for key, payload in db.execute("select key, payload from recovery_active"):
        kind = str(decode(key)).partition(":")[0]
        good = kind in HISTORY
        if kind == "command":
            good = json.loads(decode(payload)).get("state") in ENDED
        elif kind == "history_gap":
            # The Trader could not look far enough back. That hides the end of an order of its
            # own, so it only means nothing when there never was one.
            good = not count("orders")
        if not good:
            kind = kind if kind.replace("_", "").isalnum() and len(kind) < 30 else "unknown"
            odd[kind] = odd.get(kind, 0) + 1
    found += [f"{n} recovery {k}" for k, n in sorted(odd.items())]

    seen = []
    for (payload,) in db.execute("select payload from fills where active = 1"):
        fill = decode(payload)
        if type(fill) is not FillRecord:
            raise TypeError("fills")
        e = fill.event
        mine = (fill.order_key, fill.strategy) != (None, None) or (
            e.order_link_id is not None and parse_order_link_id(e.order_link_id) is not None
        )
        seen.append(
            None
            if mine
            else Outside(
                e.exec_id,
                e.exchange_order_id,
                e.symbol.value,
                e.qty.value,
                e.price.value,
                milliseconds(e.exec_time),
            )
        )
    if len(seen) != len(expected.fills) or set(seen) != expected.fills:
        found.append(f"{len(seen)} fills without an owner that are not exactly the expected ones")
    return found


# --- nothing secret -------------------------------------------------------------------------

# Answers that may be kept as they came. Anything that is not named is not kept, above all
# /v5/user/query-api, which repeats the key.
KEPT = frozenset(
    {
        "/v5/market/time",
        "/v5/market/tickers",
        "/v5/market/instruments-info",
        "/v5/market/risk-limit",
        "/v5/market/funding/history",
        "/v5/market/mark-price-kline",
        "/v5/account/info",
        "/v5/account/wallet-balance",
        "/v5/account/transaction-log",
        "/v5/position/list",
        "/v5/position/trading-stop",
        "/v5/execution/list",
        "/v5/order/create",
        "/v5/order/realtime",
        "/v5/order/history",
    }
)
SECRET = ("apikey", "secret", "signature", "token", "password")


def harmless(body: Any) -> bool:
    """False when any field is named like a key, a secret, a signature or a token."""
    if isinstance(body, Mapping):
        names = [str(k).lower().replace("_", "").replace("-", "") for k in body]
        if any(n == "sign" or any(s in n for s in SECRET) for n in names):
            return False
        return all(harmless(v) for v in body.values())
    return all(harmless(v) for v in body) if isinstance(body, list) else True


def holding(folder: Path, secrets: Sequence[str]) -> list[str]:
    """Files under `folder` that contain one of these texts. Only the names are returned."""
    needles = [s.encode(code) for s in secrets for code in ("utf-8", "utf-16-le")]
    if not needles or not all(needles):
        raise ValueError("there is nothing to look for")
    out = []
    for path in sorted(p for p in folder.rglob("*") if p.is_file()):
        body = path.read_bytes()
        if any(n in body for n in needles):
            out.append(path.relative_to(folder).as_posix())
    return out


def where(problem: BaseException) -> str:
    """The kind and the place of an error, never its text, which may repeat a request."""
    if isinstance(problem, BaseExceptionGroup):
        return "; ".join(where(p) for p in problem.exceptions)
    frames = traceback.extract_tb(problem.__traceback__)
    last = f" at {Path(frames[-1].filename).name}:{frames[-1].lineno}" if frames else ""
    return type(problem).__name__ + last


@contextmanager
def quiet() -> Iterator[None]:
    """An unexpected end shows what kind of error it was and where, and nothing else."""
    try:
        yield
    except Exception as problem:
        print("the program ended:", where(problem), file=sys.stderr)
        raise SystemExit(1) from None
