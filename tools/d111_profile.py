"""Synthetic diagnostics outside the uninstrumented D111 timing runs."""

import json
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

import d111_baseline as bench

original_worker = bench.worker


def instrument(role, path, nonce, stats):
    if role == "Trader":
        from richletsgo.storage.sqlite import SqliteDatabase

        submit = SqliteDatabase._submit
        counts = Counter()
        wall = Counter()
        cpu = Counter()
        target = path.parent / "profile.json"
        started = None

        def measured(self, callback):
            nonlocal started
            frame = sys._getframe(1)
            group = "other"
            while frame:
                module = frame.f_globals.get("__name__", "")
                if module.endswith("oms.synchronizer") and frame.f_code.co_name in (
                    "synchronize",
                    "tick",
                ):
                    group = "sync." + frame.f_code.co_name
                    break
                if module.endswith("control.service") and frame.f_code.co_name == "tick":
                    group = "control.tick"
                    break
                if module.endswith("notify.telegram"):
                    group = "bot." + frame.f_code.co_name
                    break
                frame = frame.f_back
            key = group + "/" + callback.__name__

            def run():
                nonlocal started
                if not stats[3]:
                    return callback()
                if started is None:
                    started = time.perf_counter(), time.process_time()
                t = time.perf_counter()
                c = time.thread_time()
                result = callback()
                cpu[key] += time.thread_time() - c
                wall[key] += time.perf_counter() - t
                counts[key] += 1
                if t - started[0] >= 65 and not target.exists():
                    target.write_text(
                        json.dumps(
                            dict(
                                cpu=cpu,
                                wall=wall,
                                n=counts,
                                seconds=t - started[0],
                                process_cpu=time.process_time() - started[1],
                            )
                        ),
                        encoding="utf8",
                    )
                return result

            return submit(self, run)

        SqliteDatabase._submit = measured
    original_worker(role, path, nonce, stats)


def launcher():
    # The venv redirector waits for its interpreter. Probe only the handle we own.
    with subprocess.Popen(
        [sys.executable, "-I", "-c", "import os,time;print(os.getpid(),flush=True);time.sleep(3)"],
        stdout=subprocess.PIPE,
    ) as child:
        if int(child.stdout.readline()) == child.pid:
            return None
        return bench.snapshot(int(child._handle))[1]


if __name__ == "__main__":
    print("venv launcher MiB", launcher(), flush=True)
    bench.worker = instrument
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        bench.trial(folder, False, 0, 68)
        print((folder / "profile.json").read_text(encoding="utf8"))
