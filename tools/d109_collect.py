"""D109 stage-a collection (M2-12 5a): fetch raw ETF daily bars and Bybit specs, then freeze.

    python tools/d109_collect.py fetch   # network: writes raw files + fetch log (run once)
    python tools/d109_collect.py build   # offline: checks raw files, writes the manifest

`build` requires the optional `exchange_calendars` package (not a project dependency) and
exits non-zero if any M2-12 2.2 rejection or close mismatch is found. No signals or P&L.
"""

import argparse
import hashlib
import importlib.metadata
import json
import subprocess
import sys
import time
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

from richletsgo.research.d109.etf import (
    END,
    START,
    TOLERANCE,
    Bar,
    Exception_,
    Override,
    apply_override,
    check,
    compare,
    freeze_stops,
    in_range,
    parse_cnbc,
    parse_yahoo,
    to_csv,
)

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs/reports/D109-etf"
RAW = OUT / "raw"
LOG = OUT / "fetch-log.json"
MANIFEST = ROOT / "docs/reports/D109-etf-manifest.json"
SYMBOLS = ("SPY", "QQQ")
CONTRACTS = {"SPY": "SPYUSDT", "QQQ": "QQQUSDT"}
AGENT = "Mozilla/5.0 (research data client)"
# 2004-01-02 00:00 EST and 2026-10-31 00:00 EDT (America/New_York), as Unix seconds.
YAHOO_P1, YAHOO_P2 = 1073019600, 1793419200
# The only stop in the first build (SPY 2009-07-16 close 1.117% apart, O/H/L equal; S&P 500
# +0.86% that day). The user chose the second-source close on 2026-12-09, before any signal.
OVERRIDES = (Override("SPY", "2009-07-16", 93.11000061035156, 94.15, "user 2026-12-09 (PR #97)"),)
# Second-source gaps found in the first build. 2019-10-23: no row in CNBC, and Nasdaq's
# public history has no row either, so no independent close exists; the primary row passed
# every rejection rule. 2023-04-06: no row in CNBC. QQQ 2004-12-01: CNBC open 39.226 is below
# its own low 39.27; the closes agree (39.92). Decided by Claude under the user's 2026-12-09
# standing rule for minor data decisions, before any signal was computed.
DELEGATED = "Claude 2026-12-09 under the user's standing rule for minor decisions (PR #97)"
EXCEPTIONS = (
    Exception_("SPY", "2019-10-23", "secondary_missing", DELEGATED, "CNBC and Nasdaq lack it"),
    Exception_("SPY", "2023-04-06", "secondary_missing", DELEGATED, "CNBC lacks it"),
    Exception_("QQQ", "2019-10-23", "secondary_missing", DELEGATED, "CNBC and Nasdaq lack it"),
    Exception_("QQQ", "2023-04-06", "secondary_missing", DELEGATED, "CNBC lacks it"),
    Exception_("QQQ", "2004-12-01", "secondary_rejected", DELEGATED, "CNBC open < low"),
)


def sources(symbol: str) -> dict[str, str]:
    return {
        f"yahoo-{symbol}.json": (
            f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
            f"?period1={YAHOO_P1}&period2={YAHOO_P2}&interval=1d&events=div,split"
        ),
        f"cnbc-{symbol}.json": (
            f"https://ts-api.cnbc.com/harmony/app/bars/{symbol}/1D/"
            "20040102000000/20261031000000/unadjusted/EST5EDT.json"
        ),
        f"bybit-{CONTRACTS[symbol]}.json": (
            "https://api.bybit.com/v5/market/instruments-info"
            f"?category=linear&symbol={CONTRACTS[symbol]}"
        ),
    }


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def fetch() -> None:
    if LOG.exists():
        sys.exit(f"{LOG} exists: raw files are frozen, refusing to fetch again")
    RAW.mkdir(parents=True, exist_ok=True)
    entries = []
    for symbol in SYMBOLS:
        for name, url in sources(symbol).items():
            request = urllib.request.Request(url, headers={"User-Agent": AGENT})
            with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
                status, body = response.status, response.read()
            fetched = datetime.now(UTC).isoformat(timespec="seconds")
            if status != 200:
                sys.exit(f"{url} returned HTTP {status}")
            (RAW / name).write_bytes(body)
            entries.append(
                {"file": name, "url": url, "fetched_at": fetched, "sha256": sha256(body)}
            )
            time.sleep(1.0)
    LOG.write_text(json.dumps(entries, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(f"fetched {len(entries)} files")


def contract(raw: bytes) -> dict[str, object]:
    item = json.loads(raw)["result"]["list"][0]
    return {
        "symbol": item["symbol"],
        "status": item["status"],
        "qtyStep": item["lotSizeFilter"]["qtyStep"],
        "minOrderQty": item["lotSizeFilter"]["minOrderQty"],
        "tickSize": item["priceFilter"]["tickSize"],
    }


def build() -> None:
    import exchange_calendars as xc  # type: ignore[import-untyped]

    entries = json.loads(LOG.read_text(encoding="utf-8"))
    names = [e["file"] for e in entries]
    expected = sorted(name for symbol in SYMBOLS for name in sources(symbol))
    if sorted(names) != expected:
        sys.exit(f"fetch log files {sorted(names)} != expected {expected}")
    log = {e["file"]: e for e in entries}
    calendar = xc.get_calendar("XNYS", start=START, end=END)
    sessions = [d.date().isoformat() for d in calendar.sessions_in_range(START, END)]
    files: list[dict[str, object]] = []
    symbols: dict[str, dict[str, object]] = {}
    stop: list[str] = []
    frozen: dict[str, list[Bar]] = {}
    for name, entry in sorted(log.items()):
        body = (RAW / name).read_bytes()
        if sha256(body) != entry["sha256"]:
            sys.exit(f"{name} changed since fetch")
        files.append({**entry, "bytes": len(body)})
    for symbol in SYMBOLS:
        yahoo = parse_yahoo((RAW / f"yahoo-{symbol}.json").read_bytes())
        cnbc_all = parse_cnbc((RAW / f"cnbc-{symbol}.json").read_bytes())
        primary, secondary = in_range(yahoo.bars), in_range(cnbc_all)
        result, second_result = check(primary, sessions), check(secondary, sessions)
        raw_diff = compare(primary, secondary)
        applied = []
        for rule in OVERRIDES:
            if rule.symbol == symbol:
                primary, record = apply_override(primary, secondary, rule)
                applied.append(record)
        result = check(primary, sessions)
        diff = compare(primary, secondary)
        splits = [s for s in yahoo.splits if START <= str(s["day"]) <= END]
        frozen[symbol] = primary
        mine = [e for e in EXCEPTIONS if e.symbol == symbol]
        stop += freeze_stops(symbol, result, second_result, diff, mine, secondary)
        if splits:
            stop.append(f"{symbol} split in range needs the M2-12 2.2 factor step: {splits}")
        if not yahoo.adjusted_differs:
            stop.append(f"{symbol} no evidence that Yahoo close is dividend-unadjusted")
        symbols[symbol] = {
            "primary": {
                "source": "yahoo",
                "rows": len(primary),
                "dropped_out_of_range": len(yahoo.bars) - len(primary),
                "first": primary[0].day if primary else None,
                "last": primary[-1].day if primary else None,
                "rejections": result.rejections,
                "missing": result.missing,
                "splits_in_range": splits,
                "dividend_events": yahoo.dividends,
                "close_differs_from_adjclose": yahoo.adjusted_differs,
                "overrides": applied,
            },
            "secondary": {
                "source": "cnbc",
                "rows": len(secondary),
                "dropped_out_of_range": len(cnbc_all) - len(secondary),
                "rejections": second_result.rejections,
                "missing": second_result.missing,
                "exceptions": [
                    {"day": e.day, "kind": e.kind, "approval": e.approval, "reason": e.reason}
                    for e in mine
                ],
            },
            "raw_close_comparison": {
                "max_relative": raw_diff.max_relative,
                "max_day": raw_diff.max_day,
                "over_tolerance": raw_diff.over,
            },
            "close_comparison": {
                "formula": "|C2 - C1| / C1, C1 = primary (Yahoo) close",
                "tolerance": TOLERANCE,
                "compared": diff.compared,
                "max_relative": diff.max_relative,
                "max_day": diff.max_day,
                "over_tolerance": diff.over,
                "only_primary": diff.only_primary,
                "only_secondary": diff.only_secondary,
            },
            "contract": contract((RAW / f"bybit-{CONTRACTS[symbol]}.json").read_bytes()),
        }
    if not stop:
        for symbol in SYMBOLS:
            text = to_csv(frozen[symbol])
            (OUT / f"{symbol}.csv").write_text(text, encoding="utf-8", newline="\n")
            symbols[symbol]["frozen"] = {
                "file": f"docs/reports/D109-etf/{symbol}.csv",
                "rows": len(frozen[symbol]),
                "sha256": sha256(text.encode("utf-8")),
            }
    missing_any = any(check(frozen[s], sessions).missing for s in SYMBOLS)
    commit = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True)
    manifest = {
        "decision": "D109",
        "spec": "docs/tasks/M2-12-d109-index-dip.md",
        "stage": "a (collection and freeze; no signals or P&L computed)",
        "range": [START, END],
        "calendar": {
            "library": "exchange_calendars",
            "version": importlib.metadata.version("exchange_calendars"),
            "name": "XNYS",
            "sessions": len(sessions),
        },
        "stage1_data_status": "INDETERMINATE (missing session)" if missing_any else "COMPLETE",
        "frozen": not stop,
        "freeze_stopped": stop,
        "tool_commit": commit.strip(),
        "files": files,
        "symbols": symbols,
    }
    MANIFEST.write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n"
    )
    print(f"manifest written; stop={len(stop)} missing={missing_any}")
    if stop:
        sys.exit("freeze stopped: " + "; ".join(stop))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("fetch", "build"))
    args = parser.parse_args()
    fetch() if args.mode == "fetch" else build()


if __name__ == "__main__":
    main()
