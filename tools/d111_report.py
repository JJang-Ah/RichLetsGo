"""Reduce a complete D111 trial directory. Reject smoke samples and incomplete sets."""

import argparse
import json
from pathlib import Path

from d111_baseline import summarize


def reduce_trial(row, screen):
    roles = ["Trader", "Watchdog"] + (["Dashboard"] if screen else [])
    samples = row["samples"]
    if row["roles"] != roles or len(samples) != 601:
        raise ValueError("need full 600-second series for the specified roles")
    last = -1
    for i, (elapsed, points) in enumerate(samples):
        if not last < elapsed or abs(elapsed - 120 - i) >= 1 or len(points) != len(roles):
            raise ValueError("missing or disordered sample")
        last = elapsed
    rest, polls, observations, healthy, bot_failures = row["checks"]
    if rest < 9 or polls < 28 or observations < 58 or observations != healthy or bot_failures:
        raise ValueError("missing periodic work")
    total = summarize(samples, row["host"]["cores"])
    if total != row["summary"]:
        raise ValueError("inconsistent summary")
    per_role = {}
    for j, name in enumerate(roles):
        per_role[name] = summarize(
            [(at, [points[j]]) for at, points in samples], row["host"]["cores"]
        )
    return {k: v for k, v in row.items() if k != "samples"} | {"per_role": per_role}


def report(folder):
    result = {}
    for screen in (False, True):
        trials = [
            reduce_trial(json.loads((folder / f"{n}-{int(screen)}.json").read_text("utf8")), screen)
            for n in range(3)
        ]
        worst = {key: max(row["summary"][key] for row in trials) for key in trials[0]["summary"]}
        limit = 200 if screen else 120
        result["screen" if screen else "idle"] = dict(
            trials=trials,
            worst=worst,
            ws_ok=worst["ws_p95"] <= limit,
            private_ok=worst["private_p95"] <= limit,
            pc_ok=None if screen else worst["pc_pct"] <= 1,
        )
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    print(json.dumps(report(parser.parse_args().folder), indent=2, allow_nan=False))
