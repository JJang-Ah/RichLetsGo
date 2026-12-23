"""One-shot run: registered inputs and code must match, a start record comes first, no rerun."""

import hashlib
import json
import platform
import sqlite3
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from richletsgo.backtest.codec import digest, encode, primitive

from . import report, study
from .collect import signal_spans
from .rules import COMMON_COMMIT, COMMON_HASH, RULE_ID, InputError, Market
from .store import SERIES, Store
from .study import Inputs

SCHEMA = "D114-registration-v1"
# Only these paths decide a result; documents may change after registration.
CODE = ("src/richletsgo", "tools/d114_collect.py", "tools/d114_study.py", "pyproject.toml")
SOURCES = {
    "trade5": "GET /v5/market/kline interval=5",
    "trade60": "GET /v5/market/kline interval=60",
    "mark5": "GET /v5/market/mark-price-kline interval=5, only bars starting at a settlement",
    "funding": "GET /v5/market/funding/history",
}
UNITS = "UTC milliseconds; USDT per contract unit; decimal text"


def registration_name(market: Market) -> str:
    return f"D114-{market.name}-registration.json"


def environment(calendar: Mapping[str, Any]) -> dict[str, str]:
    return {
        "python": platform.python_version(),
        "sqlite": sqlite3.sqlite_version,
        "calendar": f"{calendar['source']} {calendar['version']}",
        "calendar_sha256": digest(calendar),
    }


def input_document(
    store: Store, inputs: Inputs, audit_sha256: str, evidence_table: Mapping[str, Any]
) -> dict[str, Any]:
    """Everything that identifies this market's inputs, rebuilt the same way before the run."""
    bundle = store.document("bundle")
    market = store.market
    result = {
        "windows": [{"data": s.data, "evaluated": s.trade} for s in market.segments],
        "sources": {k: v for k, v in SOURCES.items() if k in _used(market)},
        "units": UNITS,
        "F": bundle["F"],
        "bundle_sha256": digest(bundle),
        "evidence": evidence_table,
        "evidence_sha256": inputs.evidence.sha256,
        "selection_sha256": digest(inputs.selection),
        "audit": inputs.audit,
        "audit_sha256": audit_sha256,
        "data_hash": inputs.audit["data_hash"],
        "series": store.summary(),
        "contracts": {
            c.text(): {
                "spans": signal_spans(
                    market, inputs.contracts[c], [w[:2] for w in weeks], inputs.evidence
                ),
                "weeks": weeks,
                "values": inputs.specs[c].values,
                "tiers": inputs.specs[c].tiers,
                "substitutes": sorted(inputs.specs[c].substitutes),
                "preserved": sorted(inputs.specs[c].preserved),
                "split_factor": inputs.specs[c].factor,
            }
            for c, weeks in study.ranked_weeks(inputs.selection).items()
        },
    }
    if market.name == "coin":
        kept = ("symbol", "launch", "status", "delist", "included", "reason", "evidence_at")
        result |= {
            "pool_sha256": bundle["pool_sha256"],
            "d98_file_sha256": store.identity("d98_file"),
            "population": [{k: row[k] for k in kept} for row in bundle["contracts"]],
            "status_counts": bundle["status_counts"],
            "included_sha256": bundle["included_sha256"],
            "excluded_sha256": bundle["excluded_sha256"],
        }
    else:
        result |= {
            "population": [
                {
                    "contract": c.text(),
                    "begin": x.begin,
                    "delist": x.delist,
                    "source": x.source,
                }
                for c, x in inputs.contracts.items()
            ],
            "reference": None if inputs.reference is None else inputs.reference.body(),
        }
    return json_value(result)


def _used(market: Market) -> set[str]:
    return set(SERIES) if market.name == "stock" else {"trade5", "mark5"}


def json_value(value: dict[str, Any]) -> dict[str, Any]:
    return dict(json.loads(encode(value)))


def registration(
    market: Market,
    inputs: Mapping[str, Any],
    code: Mapping[str, str],
    commit: str,
    env: Mapping[str, str],
) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "market": market.name,
        "rule": {"id": RULE_ID, "common_hash": COMMON_HASH, "documents_commit": COMMON_COMMIT},
        "code": {"commit": commit, "objects": dict(code)},
        "environment": dict(env),
        "inputs": inputs,
        "inputs_sha256": digest(inputs),
        "command": f"python tools/d114_study.py {market.name} run --single-run --config <config> --evidence <table>",
    }


def check_static(
    registered: Mapping[str, Any],
    market: Market,
    code: Mapping[str, str],
    env: Mapping[str, str],
) -> None:
    """Everything that can be compared before any market data is opened."""
    if registered.get("schema") != SCHEMA or registered.get("market") != market.name:
        raise ValueError("registration belongs to another market or layout")
    if registered["rule"] != {
        "id": RULE_ID,
        "common_hash": COMMON_HASH,
        "documents_commit": COMMON_COMMIT,
    }:
        raise ValueError("registration names other common rules")
    if registered["code"]["objects"] != dict(code):
        raise ValueError("code differs from the registered code")
    if registered["environment"] != dict(env):
        raise ValueError("Python, SQLite or calendar differs from the registration")
    if registered["inputs_sha256"] != digest(registered["inputs"]):
        raise ValueError("registered inputs do not match their own hash")


def check_inputs(
    registered: Mapping[str, Any], inputs: Mapping[str, Any], frozen: str | None
) -> None:
    if digest(inputs) != registered["inputs_sha256"]:
        raise ValueError("inputs differ from the registration")
    if frozen != registered["inputs_sha256"]:
        raise ValueError("the database was not frozen for this registration")


def start_record(directory: Path, market: Market) -> Path:
    return directory / f"D114-{market.name}-run.json"


def outcome_names(market: Market) -> tuple[str, ...]:
    """Any of these published in docs/reports means the only run of this market is used up."""
    return tuple(f"D114-{market.name}-{name}.json" for name in ("run", "result", "failure"))


def run_once(
    directory: Path,
    market: Market,
    facts: Mapping[str, Any],
    compute: Callable[[], dict[str, str]],
) -> dict[str, str]:
    """Leave the start record, then compute and write. Any later attempt is refused.

    An input error ends the only run as undecided. Any other failure is recorded and raised.
    """
    marker = start_record(directory, market)
    with marker.open("x", encoding="utf-8", newline="\n") as out:
        out.write(encode(facts) + "\n")
    try:
        texts = compute()
    except InputError as exc:
        texts = report.undecided(market, str(exc), facts)
    except Exception as exc:
        failure = {**primitive(facts), "error": type(exc).__name__, "message": str(exc)}
        path = directory / f"D114-{market.name}-failure.json"
        path.write_text(encode(failure) + "\n", encoding="utf-8", newline="\n")
        raise
    hashes = {}
    for name, text in texts.items():
        raw = text.encode("utf-8")
        with (directory / name).open("xb") as stream:
            stream.write(raw)
        hashes[name] = hashlib.sha256(raw).hexdigest()
    sums = "".join(f"{value}  {name}\n" for name, value in sorted(hashes.items()))
    with (directory / f"D114-{market.name}-SHA256SUMS").open("xb") as stream:
        stream.write(sums.encode())
    return hashes
