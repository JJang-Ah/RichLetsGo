"""D111 B import isolation and unchanged A-format bytes."""

import hashlib
import subprocess
import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    ("role", "excluded"),
    [
        (
            "richletsgo_watchdog.__main__",
            (
                "richletsgo.config",
                "richletsgo.strategy",
                "richletsgo.risk",
                "richletsgo.oms",
                "richletsgo.storage.sqlite",
                "richletsgo.live",
                "richletsgo.backtest",
                "richletsgo.research",
                "fastapi",
                "uvicorn",
                "richletsgo_dashboard",
            ),
        ),
        (
            "richletsgo.app",
            (
                "richletsgo.backtest",
                "richletsgo.research",
                "richletsgo_dashboard",
                "richletsgo.marketdata.ingest",
            ),
        ),
        (
            "richletsgo_dashboard.__main__",
            ("richletsgo.backtest", "richletsgo.research", "richletsgo.app"),
        ),
    ],
)
def test_clean_process_imports(role, excluded):
    snippet = """import sys,importlib
sys.path.insert(0,sys.argv[1])
importlib.import_module(sys.argv[2])
for prefix in sys.argv[3:]:
    if any(k==prefix or k.startswith(prefix+'.') for k in sys.modules):
        raise RuntimeError(prefix)
"""
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            snippet,
            str(Path(__file__).resolve().parents[1] / "src"),
            role,
            *excluded,
        ],
        check=True,
    )


def test_legacy_paths_and_frozen_a_hashes():
    from richletsgo import canonical, trade_ledger
    from richletsgo.backtest.codec import digest, encode, primitive
    from richletsgo.backtest.results import Trade, TradeLedger
    from richletsgo.domain import StrategyId, Symbol
    from richletsgo.storage import codec

    assert (primitive, encode, digest) == (canonical.primitive, canonical.encode, canonical.digest)
    assert Trade is trade_ledger.Trade and TradeLedger is trade_ledger.TradeLedger
    dt = datetime(2026, 1, 1, tzinfo=UTC)
    assert (
        digest({"한글": Decimal("0.0100"), "event": dt})
        == "2fdc11a1c0935c76f33b68a820ddecabb5312ac85b5ec2229390f4f81780757d"
    )
    trade = Trade("e", StrategyId.S1, Symbol.BTCUSDT, "LONG", dt, Decimal("0.1"), Decimal("2"))
    payload = codec.encode(trade)
    assert (
        hashlib.sha256(payload.encode()).hexdigest()
        == "39fa6ebaf133ef491c7b22d8384d3f7321c802360cd1009b9402981a9b82f870"
    )
    assert codec.decode(payload) == trade


def test_shared_control_policy():
    from richletsgo import loopback
    from richletsgo_dashboard import security

    for name in ("HEADERS", "LOOPBACK", "allowed_hosts", "same_origin", "require_loopback"):
        assert getattr(loopback, name) is getattr(security, name)


def test_paired_sequence(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "tools"))
    from d111_pair import sequence

    pairs = list(sequence(3))
    assert len(pairs) == 12
    assert pairs[::2] == [(i, screen, "before") for i in range(3) for screen in (False, True)]
    assert pairs[1::2] == [(i, screen, "after") for i in range(3) for screen in (False, True)]
