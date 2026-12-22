"""D112: fetch 1999-2003 SPY/QQQ daily bars once, check them and freeze CSVs (M2-13 section 2)."""

import hashlib
import json
import sys
import time
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

from richletsgo.research.d109.etf import check, compare, in_range, parse_cnbc, parse_yahoo, to_csv

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs/reports/D112-etf"
FIRST = {"SPY": "1999-01-04", "QQQ": "1999-03-10"}
LAST = "2003-12-31"


def urls(symbol: str) -> dict[str, str]:
    return {
        f"yahoo-{symbol}.json": f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
        "?period1=915148800&period2=1073019600&interval=1d&events=div,split",
        f"cnbc-{symbol}.json": f"https://ts-api.cnbc.com/harmony/app/bars/{symbol}/1D/"
        "19990101000000/20050101000000/unadjusted/EST5EDT.json",
    }


def main() -> None:
    import exchange_calendars as xc  # type: ignore[import-untyped]

    raw = OUT / "raw"
    if (OUT / "manifest.json").exists():
        sys.exit("already frozen")
    log = []
    for symbol in FIRST:
        for name, url in urls(symbol).items():
            if not (raw / name).exists():
                request = urllib.request.Request(
                    url, headers={"User-Agent": "Mozilla/5.0 (research data client)"}
                )
                for attempt in range(4):
                    with urllib.request.urlopen(request, timeout=40) as response:  # noqa: S310
                        body = response.read()
                    if b'"status":"ERROR"' not in body:
                        break
                    time.sleep(2 + attempt)
                else:
                    sys.exit(f"{name}: source returned an error four times")
                (raw / name).write_bytes(body)
            body = (raw / name).read_bytes()
            log.append({"file": name, "url": url, "sha256": hashlib.sha256(body).hexdigest()})
    result: dict[str, object] = {"fetched": datetime.now(UTC).isoformat(), "files": log}
    for symbol, first in FIRST.items():
        calendar = xc.get_calendar("XNYS", start="1999-01-01", end="2004-01-31")
        sessions = [d.date().isoformat() for d in calendar.sessions_in_range(first, LAST)]
        yahoo = parse_yahoo((raw / f"yahoo-{symbol}.json").read_bytes())
        bars = in_range(yahoo.bars, first, LAST)
        second = in_range(parse_cnbc((raw / f"cnbc-{symbol}.json").read_bytes()), first, LAST)
        verdict, diff = check(bars, sessions), compare(bars, second)
        text = to_csv(bars)
        (OUT / f"{symbol}.csv").write_text(text, encoding="utf-8", newline="\n")
        result[symbol] = {
            "rows": len(bars),
            "sessions": len(sessions),
            "missing": verdict.missing,
            "rejections": verdict.rejections,
            "splits": yahoo.splits,
            "close_vs_cnbc": {
                "compared": diff.compared,
                "max_relative": diff.max_relative,
                "max_day": diff.max_day,
                "over_1pct": diff.over,
                "only_primary": diff.only_primary,
            },
            "sha256": hashlib.sha256(text.encode()).hexdigest(),
        }
    text = json.dumps(result, indent=2, default=str) + "\n"
    (OUT / "manifest.json").write_text(text, encoding="utf-8", newline="\n")
    print(text[:6000])


if __name__ == "__main__":
    main()
