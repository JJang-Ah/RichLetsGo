"""Run the A harness serially with fresh Windows wheel installs. No services."""

import argparse
import json
import subprocess
import sys
import tempfile
from importlib import metadata
from pathlib import Path

import d111_baseline as bench


def one(screen, output, smoke):
    import richletsgo
    from richletsgo import app

    if not Path(richletsgo.__file__).resolve().is_relative_to(Path(sys.prefix).resolve()):
        raise RuntimeError("wheel install required")
    del app
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        result = bench.trial(root, screen, 2 if smoke else 120, 5 if smoke else 600)
        result["disk_bytes"] = {
            pat: sum(f.stat().st_size for f in root.rglob(pat) if f.is_file())
            for pat in ("*.sqlite*", "*.log*")
        }
        result["packages"] = {d.name: d.version for d in metadata.distributions()}
        output.write_text(json.dumps(result), encoding="utf8")


def sequence(repeats):
    for n in range(repeats):
        for screen in (False, True):
            for name in ("before", "after"):
                yield n, screen, name


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("before", "core", "dashboard", "output"):
        parser.add_argument("--" + key, required=True, type=Path)
    parser.add_argument("--before-dashboard", type=Path, help="Optional screen-enabled baseline")
    parser.add_argument("--smoke", action="store_true")
    args = parser.parse_args()
    args.output.mkdir(exist_ok=False)
    for name in ("before", "after"):
        (args.output / name).mkdir()
    for n, screen, name in sequence(1 if args.smoke else 3):
        baseline = args.before_dashboard if screen and args.before_dashboard else args.before
        python = baseline if name == "before" else (args.dashboard if screen else args.core)
        output = args.output / name / f"{n}-{int(screen)}.json"
        print(n, screen, name, flush=True)
        subprocess.run(
            [
                str(python),
                "-I",
                "-c",
                "import sys;sys.path.insert(0,sys.argv[1]);from d111_pair import one,Path;"
                "one(sys.argv[2]=='1',Path(sys.argv[3]),sys.argv[4]=='1')",
                str(Path(__file__).resolve().parent),
                str(int(screen)),
                str(output.resolve()),
                str(int(args.smoke)),
            ],
            check=True,
        )


if __name__ == "__main__":
    main()
