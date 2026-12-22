"""Serial, fresh-process D111 C comparison, using synthetic test fixtures only."""

import argparse
import asyncio
import json
import subprocess
import sys
import tempfile
from pathlib import Path

from d111_baseline import restrict

ROOT = Path(__file__).resolve().parents[1]


async def measure(root, mode):
    from d111_load import replay
    from test_d111_tick import probe

    if mode == "protection":
        return await replay(root)
    if mode == "notices":
        return await notices(root)
    results = {}
    for name, count in (("", 1), ("open", 10), ("write", 7), ("unknown", 1)):
        results[name or "healthy"] = [
            await probe(root / f"{name}{n}", name, n) for n in range(1, count + 1)
        ]
    return results


async def notices(root):
    from dataclasses import replace
    from datetime import timedelta

    from test_oms import execution, order
    from test_telegram import runtime

    from richletsgo.canonical import digest
    from richletsgo.domain import StrategyId
    from richletsgo.storage.contracts import FillRecord, FillStatus

    db, _, clock, bot, tg, _ = await runtime(root)
    tg.users = (1, 2)
    tg.policy = replace(tg.policy, queue_limit=6)
    sent_keys = []

    async def drain():
        await tg.scheduled_once()
        async with db.unit_of_work() as u:
            sent_keys.extend(k for k, _ in u.recovery.active("telegram_outbox:"))
        await tg.send_once()

    at = clock.now() - timedelta(minutes=3)
    events = [execution(order(), exec_id=f"fill-{i}", at=at) for i in range(4)]
    async with db.unit_of_work() as u:
        u.fills.add(FillRecord(events[0], FillStatus.PENDING_ATTRIBUTION, None, None))
        for event in events[1:]:
            u.fills.add(FillRecord(event, FillStatus.BOOKED, None, StrategyId.S1))
        await u.commit()
    await drain()
    tg.boot = "next"
    async with db.unit_of_work() as u:
        u.fills.replace(FillRecord(events[0], FillStatus.BOOKED, None, StrategyId.S1))
        late = execution(order(), exec_id="late", at=at - timedelta(hours=1))
        u.fills.add(FillRecord(late, FillStatus.BOOKED, None, StrategyId.S2))
        await u.commit()
    for _ in range(4):
        await drain()
    if len(bot.sent) != 14 or len(set(sent_keys)) != 14:
        raise RuntimeError("missing or duplicated notification")
    return digest([sent_keys, bot.sent])


def worker():
    _, _, tree, mode, target = sys.argv
    sys.path[:0] = [str(Path(tree) / "src"), str(ROOT / "tests")]
    sys.addaudithook(restrict)
    import richletsgo

    if not Path(richletsgo.__file__).resolve().is_relative_to(Path(tree) / "src"):
        raise RuntimeError("wrong package")
    with tempfile.TemporaryDirectory() as tmp:
        result = asyncio.run(measure(Path(tmp), mode))
    Path(target).write_text(json.dumps(result), encoding="utf8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--before", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--reverse", action="store_true", help="Run candidate first in each pair")
    args = parser.parse_args()
    args.output.mkdir(exist_ok=False)
    order = [("before", args.before), ("after", ROOT)]
    if args.reverse:
        order.reverse()
    for mode, count in (("notices", 1), ("database", 1), ("protection", 12)):
        for i in range(count):
            for label, tree in order:
                target = args.output / f"{mode}-{i}-{label}.json"
                subprocess.run(
                    [
                        sys.executable,
                        "-I",
                        "-c",
                        "import sys;sys.path.insert(0,sys.argv[1]);from d111_safety import worker;worker()",
                        str(ROOT / "tools"),
                        str(tree.resolve()),
                        mode,
                        str(target.resolve()),
                    ],
                    check=True,
                )
        print(mode, count, "pairs complete", flush=True)


if __name__ == "__main__":
    main()
