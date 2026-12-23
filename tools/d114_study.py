"""D114 judgment for one market: register the frozen inputs, then run exactly once.

register  freezes the database and writes the registration file for its own pull request.
run       needs that file merged into origin/main; refuses a second run, also after a failure.

Both first fetch origin/main and stop when it cannot be fetched or already holds an outcome.
"""

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from d114_collect import REPORTS, ROOT, coin_source, read, require_merged

from richletsgo.backtest.codec import digest, encode
from richletsgo.marketdata.ingest import load_settings
from richletsgo.research.d98.store import dataset_lock
from richletsgo.research.d103.allowlist import load_snapshot
from richletsgo.research.d103.models import SNAPSHOT_DIR
from richletsgo.research.d114 import device, pipeline, report, study
from richletsgo.research.d114.evidence import load_evidence
from richletsgo.research.d114.rules import MARKETS, Market, verify_rules
from richletsgo.research.d114.store import Store


def blob(path: str) -> bytes:
    """Committed bytes, so a local edit or Windows line endings cannot matter."""
    return subprocess.check_output(["git", "-C", str(ROOT), "cat-file", "blob", f"HEAD:{path}"])


def code_objects() -> dict[str, str]:
    return {
        path: subprocess.check_output(
            ["git", "-C", str(ROOT), "rev-parse", f"HEAD:{path}"], text=True
        ).strip()
        for path in device.CODE
    }


def refuse_published(market: Market) -> None:
    """Fetch origin/main now: a result merged there also stops an older, still merged checkout."""
    git = ["git", "-C", str(ROOT)]
    fetch = [*git, "fetch", "--quiet", "origin", "+refs/heads/main:refs/remotes/origin/main"]
    if subprocess.run(fetch).returncode:
        raise SystemExit("origin/main could not be refreshed; nothing was opened")
    listed = subprocess.check_output(
        [*git, "ls-tree", "--name-only", "refs/remotes/origin/main", "docs/reports/"], text=True
    )
    published = {Path(line).name for line in listed.splitlines()}
    published |= {p.name for p in REPORTS.glob("D114-*")}
    if found := published & set(device.outcome_names(market)):
        raise SystemExit(f"{sorted(found)[0]} is published; the market was already judged")


def prepare(
    store: Store, evidence_path: Path, calendar: dict[str, Any], d98: Any
) -> tuple[study.Inputs, dict[str, Any]]:
    """Audit again and rebuild the input document from the database itself."""
    market = store.market
    evidence = load_evidence(evidence_path, market)
    raw = json.loads(evidence_path.read_text(encoding="utf-8"))
    snapshot = load_snapshot(ROOT / SNAPSHOT_DIR)["stock"] if market.name == "stock" else None
    contracts = pipeline.population(store, evidence, snapshot)
    audit = pipeline.audit(store, contracts, evidence, d98, snapshot)
    inputs = study.load_inputs(
        store,
        contracts,
        evidence,
        audit["body"],
        calendar["calendars"]["XNYS"],
        d98,
        snapshot or (),
    )
    return inputs, device.input_document(store, inputs, audit["sha256"], raw)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("market", choices=sorted(MARKETS))
    parser.add_argument("step", choices=("register", "run"))
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=1, help="D98 verification processes")
    parser.add_argument("--single-run", action="store_true", help="required by run")
    args = parser.parse_args()
    if args.single_run != (args.step == "run"):
        parser.error("run needs --single-run, register does not take it")
    market = MARKETS[args.market]
    verify_rules(ROOT)
    refuse_published(market)
    commit = require_merged(ROOT)
    directory, _ = load_settings(args.config)
    calendar = read("D103-sessions.json")
    env, code = device.environment(calendar), code_objects()
    if args.step == "register":
        register(args, market, directory, calendar, env, code, commit)
    else:
        run(args, market, directory, calendar, env, code, commit)


def register(
    args: argparse.Namespace,
    market: Market,
    directory: Path,
    calendar: dict[str, Any],
    env: dict[str, str],
    code: dict[str, str],
    commit: str,
) -> None:
    path = directory / f"d114-{market.name}.sqlite"
    with dataset_lock(path), coin_source(market.name, directory, args.workers) as d98:
        store = Store(path, market)
        try:
            _, document = prepare(store, args.evidence, calendar, d98)
            value = device.registration(market, document, code, commit, env)
            store.freeze(value["inputs_sha256"])
        finally:
            store.close()
    target = directory / device.registration_name(market)
    target.write_text(encode(value) + "\n", encoding="utf-8", newline="\n")
    print(encode({"registration": digest(value), "inputs_sha256": value["inputs_sha256"]}))


def run(
    args: argparse.Namespace,
    market: Market,
    directory: Path,
    calendar: dict[str, Any],
    env: dict[str, str],
    code: dict[str, str],
    commit: str,
) -> None:
    if device.start_record(directory, market).exists():
        raise SystemExit("the single run already started; it is never repeated")
    registered = json.loads(blob(f"docs/reports/{device.registration_name(market)}"))
    device.check_static(registered, market, code, env)
    path = directory / f"d114-{market.name}.sqlite"
    with dataset_lock(path), coin_source(market.name, directory, args.workers) as d98:
        store = Store(path, market, readonly=True)
        try:
            inputs, document = prepare(store, args.evidence, calendar, d98)
            device.check_inputs(registered, document, store.identity("frozen"))
            facts = {
                "registration_sha256": digest(registered),
                "excluded_unproven": {c.text(): why for c, why in inputs.evidence.excluded.items()},
                "inputs_sha256": registered["inputs_sha256"],
                "code_commit": commit,
                "started_at": report.iso(time.time_ns() // 10**6),
                "runs": 1,
                "boundary_incidents": store.events("observation_incident"),
                "environment": env,
            }
            hashes = device.run_once(
                directory,
                market,
                facts,
                lambda: report.files(inputs, study.run(inputs, print), facts),
            )
        finally:
            store.close()
    print(encode(hashes))


if __name__ == "__main__":
    main()
