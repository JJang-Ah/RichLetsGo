"""The provisional display does not require a running worker or a real database."""

import json
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from richletsgo_dashboard import paper, research
from richletsgo_dashboard.app import create_app
from richletsgo_dashboard.control import Disconnected
from richletsgo_dashboard.security import Auth
from richletsgo_dashboard.source import FakeSource


def payload():
    at = research.START.isoformat()
    return dict(
        at=at,
        hour=at,
        decision=at,
        coins=[
            dict(coin=k + "USDT", score=98, side=-1, price=100, weight=-0.03)
            for k in research.COINS
        ],
        plans=[
            dict(
                name=name,
                exposure=0.12,
                total_pct=-0.01,
                mdd_pct=0.01,
                chances=1,
                won=0,
                liquidated=False,
            )
            for name in research.PLANS
        ],
        events=[dict(at=at, coin="BTCUSDT", before=0, after=-0.03, open=100)],
    )


def test_rejects_invalid_or_future_observations(tmp_path):
    p = tmp_path / "d120-paper.json"
    for data in [
        payload() | {"decision": "2026-12-23T20:00:00Z"},
        payload() | {"coins": []},
        payload() | {"plans": []},
        payload() | {"events": [{}]},
    ]:
        p.write_text(json.dumps(data))
        assert paper.read(tmp_path, research.START) is None
    p.write_text(json.dumps(payload()))
    assert paper.read(tmp_path, research.START - timedelta(minutes=1)) is None
    assert paper.read(tmp_path, research.START) is not None


def test_provisional_view_is_readonly_and_reports_delay(tmp_path, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 24, 0, 5, tzinfo=UTC)

    monkeypatch.setattr("richletsgo_dashboard.app.datetime", Clock)
    app = create_app(
        FakeSource(),
        Auth(code=lambda: None, clock=lambda: 0),
        Disconnected(),
        port=8767,
        paper_dir=tmp_path,
    )
    c = TestClient(app, base_url="http://127.0.0.1:8767")
    assert c.get("/api/paper").json()["hour"] is None
    (tmp_path / "d120-paper.json").write_text(json.dumps(payload()))
    response = c.get("/paper")
    assert (
        "갱신 지연" in response.text and "BTCUSDT" in response.text and "<form" not in response.text
    )
    data = c.get("/api/paper").json()
    assert data["delayed"] and data["fields"]["BTCUSDT-weight"] == "-3.00%"
    assert c.post("/paper").status_code == 403
    assert c.get("/api/paper", headers={"host": "outside.test"}).status_code == 400


def test_score_just_below_the_line_does_not_read_as_the_line(tmp_path, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 24, tzinfo=UTC)

    monkeypatch.setattr("richletsgo_dashboard.app.datetime", Clock)
    data = payload()
    data["coins"][0]["score"] = 96.996
    (tmp_path / "d120-paper.json").write_text(json.dumps(data))
    auth = Auth(code=lambda: None, clock=lambda: 0)
    app = create_app(FakeSource(), auth, Disconnected(), port=8767, paper_dir=tmp_path)
    text = TestClient(app, base_url="http://127.0.0.1:8767").get("/paper").text
    assert "96.99</strong>" in text and "97.00</strong>" not in text
