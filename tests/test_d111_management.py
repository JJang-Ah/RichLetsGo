"""Synthetic only. No registered services, user credentials or operational files."""

import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from richletsgo.live.trader import Trader
from richletsgo_watchdog import inspection
from richletsgo_watchdog.config import load
from richletsgo_watchdog.monitor import local_faults
from richletsgo_watchdog.service import admit_start


def test_status_does_not_equate_ready_with_entry():
    pause = SimpleNamespace(
        reason="operator",
        strategy=None,
        symbol=None,
        kind=SimpleNamespace(value="ENTRY_PAUSED_MANUAL"),
    )
    active = []
    trader = SimpleNamespace(
        ready=True,
        _boot_complete=True,
        stopping=False,
        can_enter=lambda: True,
        gate=SimpleNamespace(pauses=SimpleNamespace(active=lambda: active)),
        sync=SimpleNamespace(gateway=SimpleNamespace(connected=True)),
        last_boundary=None,
        last_commit=None,
    )

    def snapshot():
        return dict(Trader.health(trader), environment="demo", public_ws=True, entry_open=True)

    assert "진입 가능" in inspection.describe(snapshot(), "demo")
    waiting = dict(snapshot(), ready=False, entry_open=False)
    assert "진입 준비 중" in inspection.describe(waiting, "demo")
    for key in ("public_ws", "entry_open"):
        old = snapshot()
        del old[key]
        assert "진입 미확인" in inspection.describe(old, "demo")
        assert "진입 미확인" in inspection.describe(dict(old, **{key: 1}), "demo")
    active.append(pause)
    result = inspection.describe(snapshot(), "demo")
    assert "동기화 완료" in result and "진입 차단" in result and "수동 정지" in result
    pause.reason = "sensitive text"
    pause.symbol = "SPY"
    assert "sensitive" not in str(snapshot())
    assert "일부 제한" in inspection.describe(snapshot(), "demo")
    for bad in (
        {},
        dict(snapshot(), environment="live"),
        dict(snapshot(), pause_details=[]),
        dict(snapshot(), synchronized=False),
        dict(snapshot(), alive=False),
    ):
        assert "진입 미확인" in inspection.describe(bad, "demo")


def test_public_disconnect_survives_successful_reconciliation(tmp_path):
    from datetime import timedelta

    from test_m304_trader import SYMBOLS, candle, runtime

    from richletsgo.app import watchdog_state
    from richletsgo.marketdata.models import Interval

    async def run():
        _, clock, trader, _, sync, _ = await runtime(tmp_path)
        database = SimpleNamespace(entry_paused=False)
        public = True
        trader.gate.entry_ready = lambda: trader.can_enter() and public and sync.gateway.connected

        def status():
            state = watchdog_state(trader, database, public)
            return inspection.describe(dict(state, environment="demo"), "demo")

        assert await trader.boot()
        for interval in (Interval.HOUR, Interval.DAY):
            for symbol in SYMBOLS:
                await trader.accept(candle(symbol, interval))
        await trader.process_next()
        assert "진입 가능" in status()
        public = trader.ready = False
        assert "진입 차단" in status()
        clock.advance(timedelta(minutes=1))
        await trader.maintenance()
        assert trader.health()["ready"] and not trader.gate.entry_ready()
        assert "공개 시세 끊김" in status() and "진입 차단" in status()
        public = True
        database.entry_paused = True
        assert trader.gate.entry_ready() and "진입 차단" in status()
        database.entry_paused = False
        assert "진입 가능" in status()

    asyncio.run(run())


def test_inspection_and_dashboard_manual_stop(tmp_path, monkeypatch):
    config = tmp_path / "설정 파일.toml"
    config.write_text(
        Path("config.example.toml")
        .read_text("utf8")
        .replace('environment = "backtest"', 'environment = "demo"', 1),
        "utf8",
    )
    settings = load(config)
    assert not inspection.missing_fields(config, "demo")
    incomplete = tmp_path / "incomplete.toml"
    incomplete.write_text('environment="demo"\n[keystore]\nunknown="never-print"', "utf8")
    missing = inspection.missing_fields(incomplete, "demo")
    assert "control.port" in missing and "keystore.telegram_bot" in missing
    assert "never-print" not in str(missing)
    monkeypatch.setattr(inspection, "windows_backend", lambda: None)
    monkeypatch.setattr(inspection.KeyStore, "get", lambda *_: "never-print")
    calls = []

    async def fake_health(*args):
        calls.append(1)
        raise OSError("never-print")

    monkeypatch.setattr(inspection, "health", fake_health)

    def check(query=False):
        result = asyncio.run(inspection.inspect(config, "demo", "sample", query))
        assert "never-print" not in json.dumps(result)
        assert "미확인" in result["status"]
        assert str(settings.db) in result["paths"] and not settings.db.exists()
        assert result["roles"]["Trader"]["missing"] == ["bybit_demo_api"]
        return result["roles"]["Dashboard"]["blocked"]

    with pytest.raises(ValueError):
        asyncio.run(inspection.inspect(config, "live", "sample", False))
    marker = settings.state_dir / "Dashboard.json"
    assert not check() and not calls
    assert "restart_limit_Dashboard" not in asyncio.run(local_faults(settings))
    assert admit_start(marker, 0, 1, 10)
    assert not check(True) and calls == [1]
    assert "restart_limit_Dashboard" not in asyncio.run(local_faults(settings))
    assert not admit_start(marker, 1, 1, 10)
    before = marker.read_bytes()
    assert check() and "restart_limit_Dashboard" in asyncio.run(local_faults(settings))
    assert marker.read_bytes() == before
    marker.write_text("{}", "utf8")
    assert check()


@pytest.mark.skipif(not shutil.which("pwsh"), reason="PowerShell 7 required")
def test_windows_mock_service_manager(tmp_path):
    subprocess.run(
        ["pwsh", "-NoProfile", "-File", "tests/d111-management.ps1", str(tmp_path)],
        check=True,
        timeout=45,
    )
