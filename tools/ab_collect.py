"""AB-2015 candidate A: fetch nine sector ETFs' daily bars once, check them and freeze CSVs.

No signal or P&L is computed here. Raw responses stay outside the repository (--raw).
"""

import argparse
import hashlib
import json
import sys
import time
import urllib.request
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path

from richletsgo.research.d109.etf import (
    Bar,
    Exception_,
    check,
    compare,
    freeze_stops,
    in_range,
    parse_cnbc,
    parse_yahoo,
    to_csv,
)

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs/reports/AB-2015-etf"
SYMBOLS = ("XLB", "XLE", "XLF", "XLI", "XLK", "XLP", "XLU", "XLV", "XLY")
START, END = "2013-01-02", "2025-12-31"
SPLIT = {"day": "2025-12-05", "numerator": 2.0, "denominator": 1.0}
# XLF gave out XLRE shares in kind on 2016-09-19. Both sources scale earlier prices by 1.231,
# exactly like a split; any other event stops the freeze.
XLF_SPINOFF = {"day": "2016-09-19", "numerator": 1231.0, "denominator": 1000.0}
EVENTS = {s: [SPLIT] for s in ("XLB", "XLE", "XLK", "XLU", "XLY")} | {"XLF": [XLF_SPINOFF]}

# Second source only. The primary rows are used unchanged; neither day is a month end or a
# trading session of the strategy. Decided before any return was computed.
NOTE = "AB-2015 implementation reading, before any P&L, for Codex review"
GAPS = {"2019-10-23": ("XLB", "XLP", "XLV"), "2023-04-06": SYMBOLS}
EXCEPTIONS = [
    Exception_(s, day, "secondary_missing", NOTE, "CNBC has no row for this session")
    for day, names in GAPS.items()
    for s in names
]


def urls(symbol: str) -> dict[str, str]:
    return {
        f"yahoo-{symbol}.json": f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
        "?period1=1356998400&period2=1767225600&interval=1d&events=div,split",
        f"cnbc-{symbol}.json": f"https://ts-api.cnbc.com/harmony/app/bars/{symbol}/1D/"
        "20130101000000/20260101000000/unadjusted/EST5EDT.json",
    }


def fetch(url: str) -> bytes:
    request = urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0 (research data client)"}
    )
    for attempt in range(5):
        try:
            with urllib.request.urlopen(request, timeout=40) as response:  # noqa: S310
                body: bytes = response.read()
            if body.startswith(b"{") and b'"status":"ERROR"' not in body:
                return body
        except OSError as error:
            print(url.split("?")[0], error, file=sys.stderr)
        time.sleep(2 + attempt)
    sys.exit("source returned an error five times: " + url)


def scaled(bar: Bar, factor: float) -> Bar:
    def divide(value: object) -> object:
        return value / factor if isinstance(value, float) else value

    return replace(
        bar,
        open=divide(bar.open),
        high=divide(bar.high),
        low=divide(bar.low),
        close=divide(bar.close),
    )


def split_units(bars: list[Bar], symbol: str) -> list[Bar]:
    """Bring CNBC to the primary's units.

    CNBC does not scale the December 2025 splits. It scales the XLF distribution in every
    year except 2014, where its series jumps by 1.231 at both year boundaries.
    """
    if symbol == "XLF":
        return [scaled(b, 1.231) if b.day[:4] == "2014" else b for b in bars]
    if SPLIT not in EVENTS.get(symbol, []):
        return bars
    return [scaled(b, 2.0) if b.day < str(SPLIT["day"]) else b for b in bars]


def main() -> None:
    import exchange_calendars as xc  # type: ignore[import-untyped]

    parser = argparse.ArgumentParser()
    parser.add_argument("--raw", type=Path, required=True)
    raw = parser.parse_args().raw
    if (OUT / "manifest.json").exists():
        sys.exit("already frozen")
    raw.mkdir(parents=True, exist_ok=True)
    calendar = xc.get_calendar("XNYS", start="2012-12-01", end="2026-01-31")
    sessions = [d.date().isoformat() for d in calendar.sessions_in_range(START, END)]
    files, symbols, texts, stops = [], {}, {}, []
    for symbol in SYMBOLS:
        for name, url in urls(symbol).items():
            if not (raw / name).exists():
                (raw / name).write_bytes(fetch(url))
            body = (raw / name).read_bytes()
            files.append({"file": name, "url": url, "sha256": hashlib.sha256(body).hexdigest()})
        yahoo = parse_yahoo((raw / f"yahoo-{symbol}.json").read_bytes())
        bars = in_range(yahoo.bars, START, END)
        second = split_units(
            in_range(parse_cnbc((raw / f"cnbc-{symbol}.json").read_bytes()), START, END), symbol
        )
        first_check, second_check = check(bars, sessions), check(second, sessions)
        diff = compare(bars, second)
        allowed = [e for e in EXCEPTIONS if e.symbol == symbol]
        stops += freeze_stops(symbol, first_check, second_check, diff, allowed, second)
        if yahoo.splits != EVENTS.get(symbol, []):
            stops.append(f"{symbol} unexpected split events: {yahoo.splits}")
        texts[symbol] = to_csv(bars)
        symbols[symbol] = {
            "rows": len(bars),
            "first": bars[0].day,
            "last": bars[-1].day,
            "missing": first_check.missing,
            "rejections": first_check.rejections,
            "adjusted_events": yahoo.splits,
            "cash_dividends_ignored": yahoo.dividends,
            "second_source": {
                "missing": second_check.missing,
                "rejections": second_check.rejections,
                "compared": diff.compared,
                "max_relative": diff.max_relative,
                "max_day": diff.max_day,
                "over_1pct": diff.over,
            },
            "sha256": hashlib.sha256(texts[symbol].encode()).hexdigest(),
        }
    if stops:
        sys.exit("not frozen:\n" + "\n".join(stops))
    OUT.mkdir(parents=True, exist_ok=True)
    for symbol, text in texts.items():
        (OUT / f"{symbol}.csv").write_text(text, encoding="utf-8", newline="\n")
    manifest = {
        "fetched": datetime.now(UTC).isoformat(),
        "calendar": f"exchange_calendars {xc.__version__} XNYS",
        "sessions": len(sessions),
        "symbols": symbols,
        "second_source_scaling": {
            "XLF": "2014 rows divided by 1.231",
            "XLB, XLE, XLK, XLU, XLY": "rows before 2025-12-05 divided by 2",
        },
        "exceptions": [asdict(e) for e in EXCEPTIONS],
        "raw_files": files,
    }
    text = json.dumps(manifest, indent=2) + "\n"
    (OUT / "manifest.json").write_text(text, encoding="utf-8", newline="\n")
    print(text)


if __name__ == "__main__":
    main()
