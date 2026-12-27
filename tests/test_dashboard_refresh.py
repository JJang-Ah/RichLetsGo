"""Read-only dashboard integration with temporary data only."""

import asyncio
import json
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient

from richletsgo.domain import Environment
from richletsgo.risk.equity import AccountSnapshot, EquityTracker
from richletsgo.storage.codec import encode
from richletsgo.storage.sqlite import SqliteDatabase
from richletsgo_dashboard import research
from richletsgo_dashboard.app import create_app
from richletsgo_dashboard.control import Disconnected
from richletsgo_dashboard.security import Auth
from richletsgo_dashboard.source import EquityPoint, FakeSource
from richletsgo_dashboard.sqlite_source import SqliteSource


def client(source, path=None):
    app = create_app(
        source,
        Auth(code=lambda: None, clock=lambda: 0),
        Disconnected(),
        port=8765,
        research_file=path,
    )
    return TestClient(app, base_url="http://127.0.0.1:8765")


def test_completed_account_observations_only(tmp_path):
    path = tmp_path / "demo" / "trading.sqlite"
    now = datetime.now(UTC)

    async def populate():
        db = SqliteDatabase(path, "demo-account", Environment.DEMO, now=lambda: now)
        await db.migrate()
        async with db.unit_of_work() as u:
            for offset in range(3):
                at = now - timedelta(hours=offset)
                snapshot = AccountSnapshot(at, D(100 + offset), D("1.23"))
                u.recovery.put(
                    "boundary_input:" + at.isoformat() + ":account", encode((snapshot, ()))
                )
                if offset != 1:
                    u.recovery.put("boundary_checkpoint:" + at.isoformat() + ":account", "true")
                if offset == 0:
                    u.recovery.put("equity_tracker", encode(EquityTracker.open(snapshot).state))
            await u.commit()

    asyncio.run(populate())
    source = SqliteSource(path, "demo")
    assert not source.snapshot().equity
    history = source.snapshot(history=True).equity
    assert [p.equity for p in history] == [D("103.23"), D("101.23")]
    assert all(p.drawdown is None for p in history)
    c = client(source)
    assert c.get("/api/overview").json()["equity"] == "101.23"
    assert "103.23" in c.get("/equity").text
    assert "데이터가 아직 없습니다" in c.get("/equity").text
    assert "연결 대기" in c.get("/research").text


@pytest.mark.parametrize("confirmed", [True, False])
def test_old_or_unconfirmed_account(tmp_path, confirmed):
    path = tmp_path / "demo" / "trading.sqlite"
    then = datetime(2020, 1, 1, tzinfo=UTC)

    async def populate():
        db = SqliteDatabase(path, "demo-account", Environment.DEMO, now=lambda: then)
        await db.migrate()
        tracker = (
            EquityTracker.open(AccountSnapshot(then, D("250"), D("4")))
            if confirmed
            else EquityTracker.unconfirmed(then)
        )
        async with db.unit_of_work() as u:
            u.recovery.put("equity_tracker", encode(tracker.state))
            await u.commit()

    asyncio.run(populate())
    stats = client(SqliteSource(path, "demo")).get("/api/overview").json()
    assert stats["today_pnl"] == "-"
    assert stats["equity"] == ("254.00" if confirmed else "-")
    assert stats["measured_at"] == ("2020-01-01 09:00" if confirmed else "-")


def test_sample_summary():
    c = client(FakeSource())
    page = c.get("/research")
    assert "예시 기록" in page.text and "주문 없음" in page.text and "<form" not in page.text
    assert c.post("/research").status_code in (403, 405)
    data = c.get("/api/overview").json()
    assert data["fees"] == "4.145270"
    assert data["position_count"] == 2 and data["holdings"][1][-1] == "확인 필요"


def test_completed_research_report_only(tmp_path, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2027, 1, 1, tzinfo=UTC)

    monkeypatch.setattr(research, "datetime", Clock)
    path = tmp_path / "record.txt"
    lines = ["2026-12-24 to 2026-12-24 (1 days)", "decisions 7 | 97+ calls 1"]
    lines.extend(
        f"{label:22} "
        + json.dumps({"total_pct": -100, "mdd_pct": 100, "chances": 1, "liquidated": True})
        for label in research.PLANS
    )
    lines.extend(f"latest {coin}USDT score 97.0 long" for coin in research.COINS)
    data = "\n".join(lines)
    path.write_text(data, encoding="utf-8")
    c = client(FakeSource(), path)
    page = c.get("/research").text
    assert "강제청산" in page and "반올림 경계" in page and "2026-12-25 09:00" in page
    for bad in [
        data[:-15],
        data.replace("2026-12-24 to", "2023-01-01 to"),
        data.replace("97.0", "100.1"),
        data.replace("-100", "NaN"),
        data + "<script>",
    ]:
        path.write_text(bad, encoding="utf-8")
        page = c.get("/research").text
        assert "표시할 수 없습니다" in page and "<script>" not in page and "예시 기록" not in page


def test_overview_dates_follow_time_across_a_gap():
    # The PC slept from 12-22 to 12-26: most observations sit at the start of the trace.
    start = datetime(2026, 12, 22, 3, tzinfo=UTC)
    hours = [*range(24), 95, 96]

    class Gap(FakeSource):
        def snapshot(self):
            snap = super().snapshot()
            snap.equity = [EquityPoint(start + timedelta(hours=h), D(100 + h), None) for h in hours]
            return snap

    text = client(Gap()).get("/").text
    dates = re.search(r'class="dates">(.*?)</span></span>', text, re.S)[1]
    assert re.findall(r"\d\d\.\d\d", dates) == ["12.22", "12.23", "12.24", "12.25", "12.26"]


def test_plan_sizes_are_shown_as_shares_of_equity():
    text = client(FakeSource()).get("/research").text
    assert "자본의 72%" in text and "코인당 자본의 36%까지" in text and "0.72배" not in text
