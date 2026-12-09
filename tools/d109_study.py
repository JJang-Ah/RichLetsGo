"""D109 offline single replay. Stage c publishes registration; stage b uses synthetic inputs."""

import argparse
import hashlib
import importlib.metadata
import json
import subprocess
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from richletsgo.research import d109_index as model


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def json_value(value: Any) -> str:
    if isinstance(value, (Decimal, date)):
        return str(value)
    raise TypeError(type(value).__name__)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("registration", "manifest", "campaign"):
        parser.add_argument("--" + name, required=True, type=Path)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]

    def git(*cmd: str) -> str:
        return subprocess.check_output(["git", "-C", str(root), *cmd], text=True).strip()

    registration = json.loads(args.registration.read_bytes())
    if (
        not Path(model.__file__).resolve().is_relative_to(root / "src")
        or git("status", "--porcelain")
        or registration["code"] != git("rev-parse", "HEAD")
        or registration["manifest_sha256"] != digest(args.manifest)
        or registration["spec_sha256"] != digest(root / "docs/tasks/M2-12-d109-index-dip.md")
    ):
        parser.error("checkout or registration mismatch")
    manifest = json.loads(args.manifest.read_bytes())
    if (
        manifest["decision"] != "D109"
        or manifest["frozen"] is not True
        or manifest["freeze_stopped"]
        or manifest["stage1_data_status"] != "COMPLETE"
        or set(manifest["symbols"]) != set(model.SYMBOLS)
    ):
        parser.error("manifest not complete")
    import exchange_calendars as xc  # type: ignore[import-untyped,import-not-found]

    cal = manifest["calendar"]
    if (
        cal["name"] != "XNYS"
        or importlib.metadata.version("exchange_calendars") != cal["version"]
        or manifest["range"] != ["2004-01-02", "2026-10-30"]
    ):
        parser.error("calendar or scope mismatch")
    calendar = xc.get_calendar("XNYS", start=manifest["range"][0], end=manifest["range"][1])
    sessions = [stamp.date() for stamp in calendar.sessions_in_range(*manifest["range"])]
    if len(sessions) != cal["sessions"]:
        parser.error("calendar count mismatch")
    paths = {}
    terms = {}
    for s in model.SYMBOLS:
        meta = manifest["symbols"][s]
        frozen = meta["frozen"]
        expected = f"docs/reports/D109-etf/{s}.csv"
        if frozen["file"] != expected or frozen["rows"] != len(sessions):
            parser.error("CSV descriptor mismatch")
        paths[s] = args.manifest.resolve().parent / "D109-etf" / (s + ".csv")
        if frozen["sha256"] != digest(paths[s]):
            parser.error("CSV hash mismatch")
        spec = meta["contract"]
        if spec["symbol"] != s + "USDT":
            parser.error("wrong contract")
        terms[s] = model.Terms(Decimal(spec["qtyStep"]), Decimal(spec["minOrderQty"]))
    folder = args.campaign.resolve()
    if folder.is_relative_to(root):
        parser.error("campaign must be outside code checkout")
    folder.mkdir(exist_ok=False)
    (folder / "run-started").write_text(digest(args.registration), encoding="ascii")
    result = model.study(paths, terms, sessions)
    with (folder / "result.json").open("x", encoding="utf8", newline="\n") as out:
        json.dump(result, out, allow_nan=False, indent=2, sort_keys=True, default=json_value)
        out.write("\n")


if __name__ == "__main__":
    main()
