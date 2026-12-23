"""D114 input steps for one market: bundle, hourly (stock), select, bars, audit.

Refuses to run unless the reviewed code is merged into origin/main and the checkout is clean.
Order: bundle -> hand-made evidence table -> hourly (stock only) -> select -> bars -> audit.
"""

import argparse
import json
import subprocess
import time
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import richletsgo
from richletsgo.backtest.codec import encode
from richletsgo.marketdata.bybit_public import RetryPolicy, UrllibTransport
from richletsgo.marketdata.ingest import load_settings
from richletsgo.research.d98.boundaries import load_pool
from richletsgo.research.d98.store import dataset_lock
from richletsgo.research.d103.allowlist import load_snapshot
from richletsgo.research.d103.models import SNAPSHOT_DIR
from richletsgo.research.d114 import bundle, pipeline
from richletsgo.research.d114.collect import Collector
from richletsgo.research.d114.contracts import coin_pool
from richletsgo.research.d114.d98 import D98Source, verified_d98
from richletsgo.research.d114.evidence import load_evidence
from richletsgo.research.d114.guard import Client, Guard
from richletsgo.research.d114.rules import MARKETS, verify_rules
from richletsgo.research.d114.store import Store

ROOT = Path(__file__).resolve().parents[1]
REPORTS = ROOT / "docs" / "reports"
STEPS = {"coin": ("bundle", "select", "bars", "audit")}
STEPS["stock"] = ("bundle", "hourly", "select", "bars", "audit")


def require_merged(root: Path) -> str:
    """Real requests and real data only with the reviewed, merged code."""
    package = Path(str(richletsgo.__file__)).resolve().parent
    if package != (root / "src" / "richletsgo").resolve():
        raise SystemExit("the imported package is not from this checkout")
    head = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()
    if subprocess.check_output(["git", "-C", str(root), "status", "--porcelain"], text=True):
        raise SystemExit("checkout must be clean")
    merged = subprocess.run(
        ["git", "-C", str(root), "merge-base", "--is-ancestor", head, "origin/main"],
        capture_output=True,
    )
    if merged.returncode:
        raise SystemExit("this code is not merged into origin/main; nothing was requested")
    return head


def read(name: str) -> Any:
    return json.loads((REPORTS / name).read_text(encoding="utf-8"))


@contextmanager
def coin_source(market: str, directory: Path, workers: int) -> Iterator[D98Source | None]:
    if market == "stock":
        yield None
        return
    pool = load_pool(REPORTS / "D98-pool.json")
    audit = read("D98-collection-audit.json")
    path = directory / "d98-design.sqlite"
    with dataset_lock(path), verified_d98(pool, audit, path, workers=workers) as source:
        yield source


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("market", choices=sorted(MARKETS))
    parser.add_argument("step", choices=STEPS["stock"])
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--evidence", type=Path, help="announcement table for this bundle")
    parser.add_argument("--workers", type=int, default=1, help="D98 verification processes")
    parser.add_argument("--refresh", action="store_true", help="ask again for incomplete pages")
    args = parser.parse_args()
    if args.step not in STEPS[args.market]:
        parser.error(f"{args.market} has no {args.step} step")
    if (args.step == "bundle") == (args.evidence is not None):
        parser.error("every step after bundle needs --evidence")
    commit = require_merged(ROOT)
    verify_rules(ROOT)

    market = MARKETS[args.market]
    directory, base = load_settings(args.config)
    pacing = tomllib.loads(args.config.read_text(encoding="utf-8"))["d98"]["collection"]
    policy = RetryPolicy(
        pacing["pause_seconds"],
        pacing["max_attempts"],
        pacing["backoff_seconds"],
        pacing["timeout_seconds"],
    )
    pool = load_pool(REPORTS / "D98-pool.json")
    guard = Guard(UrllibTransport(), market, coin_pool(pool)[0] if args.market == "coin" else ())
    client = Client(base, transport=guard, policy=policy, sleep=time.sleep)
    path = directory / f"d114-{args.market}.sqlite"
    path.parent.mkdir(parents=True, exist_ok=True)
    with dataset_lock(path):
        store = Store(path, market)
        try:
            store.log({"event": args.step, "code_commit": commit, "at": time.time_ns() // 10**6})
            run(args, store, guard, client, directory, pool)
        finally:
            store.close()


def run(
    args: argparse.Namespace,
    store: Store,
    guard: Guard,
    client: Client,
    directory: Path,
    pool: dict[str, Any],
) -> None:
    def clock() -> int:
        return time.time_ns() // 10**6

    if args.step == "bundle":
        if store.document("bundle") is not None:
            raise SystemExit("this database already has a bundle; start a new file to retake it")
        taken = (
            bundle.coin_bundle(client, pool, clock)
            if args.market == "coin"
            else bundle.stock_bundle(client, guard, clock)
        )
        store.save_document("bundle", taken)
        print(encode({"F": taken["F"], "bundle_sha256": bundle.digest(taken)}))
        return

    evidence = load_evidence(args.evidence, store.market)
    snapshot = load_snapshot(ROOT / SNAPSHOT_DIR)["stock"] if args.market == "stock" else None
    contracts = pipeline.population(store, evidence, snapshot)
    collector = Collector(store, client, refresh=args.refresh)
    if args.step == "hourly":
        pipeline.collect_hourly(collector, guard, contracts)
        print("hourly collection complete")
        return
    with coin_source(args.market, directory, args.workers) as d98:
        if args.step == "select":
            result = pipeline.select(store, contracts, evidence, d98)
            print(encode({"selection_sha256": bundle.digest(result)}))
        elif args.step == "bars":
            pipeline.collect_selected(collector, guard, contracts, evidence, d98)
            print("selected collection complete; run audit")
        else:
            report = pipeline.audit(store, contracts, evidence, d98, snapshot)
            target = directory / f"D114-{args.market}-input-audit.json"
            target.write_text(encode(report) + "\n", encoding="utf-8", newline="\n")
            print(encode({k: report["body"][k] for k in ("status", "gate2_inputs", "counts")}))


if __name__ == "__main__":
    main()
