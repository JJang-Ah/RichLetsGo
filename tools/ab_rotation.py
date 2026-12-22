"""AB-2015 candidate A: monthly US sector ETF rotation (docs/tasks/AB-2015.md, one run)."""

import csv
import hashlib
import json
import subprocess
import sys
from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from ab_ledger import CASH, SCENARIOS, ZERO, Costs, Day, ledger_text, summarize

ROOT = Path(__file__).resolve().parents[1]
SPEC = ROOT / "docs/tasks/AB-2015.md"
DATA = ROOT / "docs/reports/AB-2015-etf"
RESULT = ROOT / "docs/reports/AB-2015-A-result.json"
SYMBOLS = ("XLB", "XLE", "XLF", "XLI", "XLK", "XLP", "XLU", "XLV", "XLY")
FIRST, LAST = "2015-01-01", "2025-12-31"
TOP, NEED = 3, 5

Prices = Mapping[str, Mapping[str, tuple[Decimal, Decimal]]]  # symbol -> day -> (open, close)


def select(returns: Mapping[str, Decimal]) -> tuple[str, ...]:
    """Best three when at least five of the returns are positive, otherwise nothing."""
    if sum(r > 0 for r in returns.values()) < NEED:
        return ()
    return tuple(sorted(returns, key=lambda s: (-returns[s], s))[:TOP])


def signals(prices: Prices, sessions: Sequence[str]) -> dict[str, tuple[str, ...]]:
    """Execution session -> targets, from closes of the month end just before that session."""
    ends = {a[:7]: a for a, b in zip(sessions, sessions[1:], strict=False) if a[:7] != b[:7]}
    out = {}
    for after, before in zip(sessions[1:], sessions, strict=False):
        year_ago = f"{int(before[:4]) - 1}{before[4:7]}"
        if after[:7] == before[:7] or year_ago not in ends:
            continue
        out[after] = select({s: p[before][1] / p[ends[year_ago]][1] - 1 for s, p in prices.items()})
    return out


def simulate(prices: Prices, costs: Costs, first: str = FIRST, last: str = LAST) -> list[Day]:
    every = sorted(next(iter(prices.values())))
    if any(sorted(p) != every for p in prices.values()):
        raise ValueError("every symbol needs the same sessions")
    targets = signals(prices, every)
    window = [d for d in every if first <= d <= last]
    if window[0] not in targets:
        raise ValueError("the first session needs a complete 12-month signal")
    cash, held, days, stopped = CASH, dict.fromkeys(prices, ZERO), [], False

    def trade(row: Day, symbol: str, quantity: Decimal, price: Decimal) -> None:
        nonlocal cash
        if not quantity:
            return
        notional = abs(quantity) * price
        cash -= quantity * price + notional * costs.trade
        held[symbol] += quantity
        row.fills += 1
        row.traded += notional
        row.fee += notional * costs.fee
        row.slippage += notional * costs.slippage

    for i, day in enumerate(window):
        row = Day(day, ZERO)
        if day in targets and not stopped:
            opens = {s: p[day][0] for s, p in prices.items()}
            equity = cash + sum((held[s] * opens[s] for s in held), ZERO)
            if equity <= 0:
                stopped = True
                change = {s: -q for s, q in held.items()}
            else:
                change = {
                    s: (equity / TOP / opens[s] if s in targets[day] else ZERO) - q
                    for s, q in held.items()
                }
            for s in sorted(change):
                if change[s] < 0:
                    trade(row, s, change[s], opens[s])
            buys = {s: q for s, q in sorted(change.items()) if q > 0}
            need = sum((q * opens[s] for s, q in buys.items()), ZERO) * (1 + costs.trade)
            scale = min(Decimal(1), max(ZERO, cash) / need) if need else ZERO
            for s, q in buys.items():
                trade(row, s, q * scale, opens[s])
        closes = {s: p[day][1] for s, p in prices.items()}
        final = i == len(window) - 1
        if final or cash + sum((held[s] * closes[s] for s in held), ZERO) <= 0:
            stopped = True
            for s in sorted(held):
                trade(row, s, -held[s], closes[s])
        value = sum((held[s] * closes[s] for s in held), ZERO)
        if not final:
            nights = (date.fromisoformat(window[i + 1]) - date.fromisoformat(day)).days
            row.funding = value * costs.funding_day * nights
            cash -= row.funding
        row.exposure, row.cash, row.equity = value, cash, cash + value
        days.append(row)
    return days


def load() -> tuple[dict[str, dict[str, tuple[Decimal, Decimal]]], dict[str, str]]:
    manifest = json.loads((DATA / "manifest.json").read_text(encoding="utf-8"))
    prices, hashes = {}, {}
    for symbol in SYMBOLS:
        body = (DATA / f"{symbol}.csv").read_bytes()
        hashes[symbol] = hashlib.sha256(body).hexdigest()
        if hashes[symbol] != manifest["symbols"][symbol]["sha256"]:
            raise ValueError(f"{symbol} does not match the frozen manifest")
        rows = list(csv.DictReader(body.decode().splitlines()))
        prices[symbol] = {r["date"]: (Decimal(r["open"]), Decimal(r["close"])) for r in rows}
        if len(prices[symbol]) != len(rows) or len(rows) != manifest["sessions"]:
            raise ValueError(f"{symbol} has duplicate or missing sessions")
    return prices, hashes


def git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=ROOT, check=True, capture_output=True, text=True
    ).stdout.strip()


def main() -> None:
    if sys.argv[1:] != ["--single-run"]:
        sys.exit("AB-2015 A runs once, after review: pass --single-run")
    if RESULT.exists():
        sys.exit("the single run already happened")
    if git("status", "--porcelain", "--untracked-files=no"):
        sys.exit("commit every change before the single run")
    prices, hashes = load()
    output: dict[str, object] = {
        "commit": git("rev-parse", "HEAD"),
        "spec_sha256": hashlib.sha256(SPEC.read_bytes().replace(b"\r\n", b"\n")).hexdigest(),
        "inputs": hashes,
    }
    for name, costs in SCENARIOS.items():
        days = simulate(prices, costs)
        output[name] = summarize(days)
        path = RESULT.with_name(f"AB-2015-A-ledger-{name}.csv")
        path.write_text(ledger_text(days), encoding="utf-8", newline="\n")
    text = json.dumps(output, indent=2) + "\n"
    RESULT.write_text(text, encoding="utf-8", newline="\n")
    print(text)


if __name__ == "__main__":
    main()
