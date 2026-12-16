"""Synthetic benchmark contracts, never launch a service from CI."""

import asyncio
from pathlib import Path

import pytest


@pytest.fixture
def bench(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "tools"))
    import d111_baseline

    return d111_baseline


def test_totals_are_per_timestamp_not_sum_of_process_percentiles(bench):
    rows = [
        (i, [[i * 0.1, 100 if i == 1 else 1, 10], [i * 0.2, 100 if i == 2 else 1, 12]])
        for i in range(20)
    ]
    report = bench.summarize(rows, 6)
    assert report["pc_pct"] == pytest.approx(5)
    assert report["core_pct"] == pytest.approx(30)
    assert report["ws_p95"] == 101
    assert report["private_p95"] == 22
    assert bench.p95(list(range(1, 21))) == 19


@pytest.mark.parametrize(
    "event", ["socket.bind", "socket.connect", "socket.sendto", "socket.getaddrinfo"]
)
def test_worker_blocks_external_address_before_io(bench, event):
    def args(host):
        return (host, 80) if event == "socket.getaddrinfo" else (None, (host, 80))

    bench.restrict(event, args("127.0.0.1"))
    for host in ["0.0.0.0", "example.invalid", "192.0.2.1", "::1"]:
        with pytest.raises(PermissionError):
            bench.restrict(event, args(host))


def test_config_only_uses_isolated_demo_db(bench, tmp_path):
    path, config = bench.prepare(tmp_path)
    assert path.parent == tmp_path
    assert config.environment.value == "demo"
    assert config.storage.db_file.is_file()
    assert config.storage.db_file.is_relative_to(tmp_path)
    assert config.control.dashboard_port != config.control.trader_port


def test_synthetic_fills_keep_old_pending_not_completed(bench, tmp_path):
    import d111_load

    report = asyncio.run(d111_load.notifications(tmp_path, old=7, recent=3))
    assert report["queue"] == 5
    assert report["begin"]["n"] > 0
    assert report["enqueue"]["n"] == 5
    assert max(n for n, _ in report["loads"]) == 4


def test_cleanup_uses_only_owned_process(bench):
    events = []

    class Child:
        def is_alive(self):
            return not events

        def terminate(self):
            events.append("terminate")

        def join(self, t):
            events.append("join")

        def close(self):
            events.append("close")

    bench.cleanup(Child())
    assert events == ["terminate", "join", "close"]


def test_report_rejects_smoke_missing_checks_and_tampering(bench):
    from d111_report import reduce_trial

    samples = [(120 + i, [[i * 0.01, 70, 52], [0, 46, 31]]) for i in range(601)]
    trial = dict(
        roles=["Trader", "Watchdog"],
        samples=samples,
        checks=[10, 30, 60, 60, 0],
        host={"cores": 4},
        summary=bench.summarize(samples, 4),
    )
    assert reduce_trial(trial, False)["per_role"]["Trader"]["ws_p95"] == 70
    for error in [dict(samples=samples[:6]), dict(checks=[0, 30, 60, 60, 0]), dict(summary={})]:
        with pytest.raises(ValueError):
            reduce_trial(trial | error, False)
