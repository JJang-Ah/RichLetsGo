"""Windows synthetic benchmark. Run with an installed RichLetsGo and a clean example."""

import argparse
import asyncio
import ctypes as ct
import http.client
import json
import math
import multiprocessing as mp
import os
import platform
import secrets
import socket
import sys
import tempfile
import time
from contextlib import ExitStack
from decimal import Decimal
from pathlib import Path

MIB = 1024**2
HOST = "127.0.0.1"
ROOT = Path(__file__).resolve().parents[1]


def restrict(event, args):
    if event in {"socket.connect", "socket.bind", "socket.getaddrinfo", "socket.sendto"}:
        address = args[0] if event == "socket.getaddrinfo" else args[1][0]
        if address != HOST:
            raise PermissionError("Synthetic benchmark only permits IPv4 loopback")


async def empty(*args, **kwargs):
    return ()


async def forever(*args):
    await asyncio.Event().wait()


def fake_trader(stats):
    from richletsgo.exchange.bybit.gateway import BybitGateway
    from richletsgo.exchange.bybit.streams import StreamRunner
    from richletsgo.live.inputs import BybitInputs
    from richletsgo.marketdata.models import Bar
    from richletsgo.risk.equity import AccountSnapshot

    async def private(self, gateway, boot):
        gateway.stream_state(True)
        if not await boot():
            raise RuntimeError("synthetic boot failed")
        await forever()

    async def public(self, accept, state):
        await state(True)
        await forever()

    async def account(self):
        return AccountSnapshot(self.clock.now(), Decimal(10000), Decimal(0))

    async def initialize(self):
        return True

    async def bar(self, symbol, interval, at):
        return Bar(
            symbol, interval, at - interval.duration, *map(Decimal, (100, 101, 99, 100, 1, 100))
        )

    async def positions(self):
        return ()

    from richletsgo.oms.synchronizer import Synchronizer

    original = Synchronizer.synchronize

    async def reconcile(self):
        ok = await original(self)
        if ok:
            stats[0] += 1
        return ok

    Synchronizer.synchronize = reconcile

    StreamRunner.private = private
    StreamRunner.public = public
    BybitGateway.initialize = initialize
    BybitGateway.maintain = forever
    BybitGateway.get_account = account
    BybitGateway.get_positions = positions
    BybitGateway.get_order_history = empty
    for name in ("get_open_orders", "get_executions", "get_cash_flows"):
        setattr(BybitGateway, name, empty)
    BybitInputs.bar = bar
    for name in ("warmup", "market", "maintain", "signals", "funding"):
        setattr(BybitInputs, name, empty)


def worker(role, path, nonce, stats):
    sys.addaudithook(restrict)
    from richletsgo import keystore
    from richletsgo.notify.bot import BotClient

    class Dummy:
        def get_password(self, item, user):
            return nonce

    def api(self, item, created):
        dummy = keystore.Secret(nonce)
        return keystore.ApiCredential(dummy, dummy, created)

    async def call(self, method, payload):
        if method == "getMe":
            return {"id": 1, "username": "synthetic_bot"}
        if method == "getUpdates":
            stats[1] += 1
            await asyncio.sleep(payload["timeout"])
            return []
        return {"message_id": 1}

    keystore.windows_backend = Dummy
    keystore.KeyStore.api = api
    BotClient.call = call
    if role == "Trader":
        fake_trader(stats)
    if role == "Watchdog":
        from richletsgo_watchdog import monitor

        original = monitor.health

        async def checked(*args):
            value = await original(*args)
            stats[2] += 1
            if (
                value["ready"]
                and value["private_ws"]
                and value["alive"]
                and "unavailable" not in value["telegram"].values()
            ):
                stats[3] += 1
            if "unavailable" in value["telegram"].values():
                stats[4] += 1
            return value

        monitor.health = checked
    from richletsgo_watchdog import service

    sys.argv = ["service", role, "--config", str(path), "--account", "synthetic"]
    service.main()


def prepare(root):
    from richletsgo.config import load_config
    from richletsgo.storage.sqlite import SqliteDatabase
    from richletsgo_watchdog.config import load

    template = (ROOT / "config.example.toml").read_text("utf-8")
    path = root / "synthetic.toml"
    with socket.socket() as a, socket.socket() as b:
        a.bind((HOST, 0))
        b.bind((HOST, 0))
        for old, sock in ((8766, a), (8765, b)):
            template = template.replace(f"port = {old}", f"port = {sock.getsockname()[1]}")
    path.write_text(
        template.replace('environment = "backtest"', 'environment = "demo"'), encoding="utf-8"
    )
    cfg = load_config(path)
    settings = load(path)
    for loc in (
        settings.state_dir,
        settings.disk,
        cfg.storage.db_file,
        cfg.paths.journal_dir,
        cfg.paths.log_dir,
        cfg.paths.backup_dir,
    ):
        if not loc.resolve().is_relative_to(root.resolve()):
            raise ValueError("unsafe configuration path")
    db = SqliteDatabase(cfg.storage.db_file, "synthetic", cfg.environment)
    asyncio.run(db.migrate())
    return path, cfg


def snapshot(handle):
    # PROCESS_MEMORY_COUNTERS_EX, two leading DWORDs followed by nine SIZE_T.
    class Counters(ct.Structure):
        _fields_ = [("cb", ct.c_uint32), ("faults", ct.c_uint32), ("size", ct.c_size_t * 9)]

    data = Counters()
    data.cb = ct.sizeof(data)
    times = (ct.c_uint64 * 4)()
    h = ct.c_void_p(handle)
    if not ct.windll.psapi.GetProcessMemoryInfo(h, ct.byref(data), data.cb):
        raise ct.WinError()
    if not ct.windll.kernel32.GetProcessTimes(h, *(ct.byref(times, i * 8) for i in range(4))):
        raise ct.WinError()
    return [(times[2] + times[3]) / 1e7, data.size[1] / MIB, data.size[8] / MIB]


def host():
    mem = (ct.c_uint64 * 8)()
    mem[0] = ct.sizeof(mem)
    if not ct.windll.kernel32.GlobalMemoryStatusEx(ct.byref(mem)):
        raise ct.WinError()
    # Only count processes. Do not inspect other processes' names or command lines.
    ids = (ct.c_uint32 * 65536)()
    used = ct.c_uint32()
    if not ct.windll.psapi.EnumProcesses(ids, ct.sizeof(ids), ct.byref(used)):
        raise ct.WinError()
    return set(ids[: used.value // 4]), dict(
        total_mib=mem[1] / MIB,
        available_mib=mem[2] / MIB,
        process_count=used.value // 4,
        cores=os.cpu_count(),
    )


def p95(values):
    return sorted(values)[math.ceil(0.95 * len(values)) - 1]


def summarize(rows, cores):
    cpu = (
        (sum(p[0] for p in rows[-1][1]) - sum(p[0] for p in rows[0][1]))
        * 100
        / (rows[-1][0] - rows[0][0])
    )
    result = dict(core_pct=cpu, pc_pct=cpu / cores)
    for index, label in [(1, "ws"), (2, "private")]:
        values = [sum(p[index] for p in samples) for _, samples in rows]
        result[label + "_p95"] = p95(values)
        result[label + "_max"] = max(values)
    return result


def overview(port):
    client = http.client.HTTPConnection(HOST, port, timeout=3)
    try:
        client.request("GET", "/api/overview")
        response = client.getresponse()
        if response.status != 200 or not isinstance(json.loads(response.read()), dict):
            raise RuntimeError("overview unavailable")
    finally:
        client.close()


def cleanup(proc):
    if proc.is_alive():
        proc.terminate()
    proc.join(10)
    if proc.is_alive():
        raise RuntimeError("test child did not terminate")
    proc.close()


def trial(root, screen, warmup, duration, *, seed=None):
    path, cfg = prepare(root)
    if seed is not None:
        seed(cfg.storage.db_file)
    ctx = mp.get_context("spawn")
    stats = ctx.Array("i", 5)
    nonce = secrets.token_hex(32)
    roles = ["Trader", "Watchdog"] + (["Dashboard"] if screen else [])
    procs = []
    start = time.monotonic()
    with ExitStack() as stack:
        for role in roles:
            proc = ctx.Process(target=worker, args=(role, path, nonce, stats), daemon=True)
            proc.start()
            stack.callback(cleanup, proc)
            procs.append(proc)

        def check():
            if not all(p.is_alive() for p in procs):
                raise RuntimeError("role exited")

        while not stats[3]:
            check()
            if time.monotonic() - start > 75:
                raise TimeoutError(f"Trader readiness {stats[:]}")
            time.sleep(0.25)
        if screen:
            overview(cfg.control.dashboard_port)
        ready = time.monotonic() - start
        print("ready", roles, ready, stats[:], flush=True)
        rows = []
        epoch = time.monotonic()
        for i in range(-warmup, duration + 1):
            target = epoch + i + warmup
            time.sleep(max(0, target - time.monotonic()))
            check()
            if screen and i % 10 == 0 and i < duration:
                overview(cfg.control.dashboard_port)
            if i == 0:
                before = stats[:]
                seen, env = host()
            if i >= 0:
                rows.append((time.monotonic() - epoch, [snapshot(p.sentinel) for p in procs]))
        check()
        if max(abs(t - warmup - i) for i, (t, _) in enumerate(rows)) >= 1:
            raise RuntimeError("missed sample")
        delta = [x - y for x, y in zip(stats[:], before, strict=True)]
        after, end = host()
        persistent = len((after & seen) - {p.pid for p in procs} - {os.getpid()})
        print("checks", delta, flush=True)
        if not stats[1] or (
            duration >= 600
            and (delta[0] < 9 or delta[1] < 28 or delta[3] < 58 or delta[3] != delta[2] or delta[4])
        ):
            raise RuntimeError(f"periodic checks missing {delta}")
        return dict(
            roles=roles,
            ready_s=ready,
            host=env,
            end=end,
            other_processes_both_samples=persistent,
            os=platform.platform(),
            python=platform.python_version(),
            checks=delta,
            summary=summarize(rows, env["cores"]),
            samples=rows,
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--smoke", action="store_true")
    args = parser.parse_args()
    if sys.platform != "win32":
        parser.error("requires Windows")
    args.output.mkdir(exist_ok=False)
    for n in range(1 if args.smoke else 3):
        for screen in (False, True):
            with tempfile.TemporaryDirectory() as tmp:
                result = trial(
                    Path(tmp), screen, 2 if args.smoke else 120, 5 if args.smoke else 600
                )
            print(result["summary"], flush=True)
            (args.output / f"{n}-{int(screen)}.json").write_text(
                json.dumps(result), encoding="utf-8"
            )


if __name__ == "__main__":
    main()
