"""Observe D120 using public Bybit candles. No account, order or official report access."""

import argparse
import json
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# One thread is enough here; the thread buffers alone would hold about 350 MB. Set before NumPy.
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")

import d120_record as rec
import numpy as np

ORIGIN_MS = int(rec.ORIGIN.astype("datetime64[ms]").astype("int64"))
BEGIN = rec.hours_since_origin(rec.START)


def current_hour() -> int:
    return (time.time_ns() // 1_000_000 - ORIGIN_MS) // rec.HOUR_MS


def stamp(hour: int) -> str:
    return datetime.fromtimestamp((ORIGIN_MS + hour * rec.HOUR_MS) / 1000, UTC).isoformat()


def validate(market: dict[str, Any]) -> None:
    o, h, low, c, f = (market[k] for k in "ohlcf")
    if (
        not all(np.isfinite(x).all() for x in (o, h, low, c, f))
        or (low <= 0).any()
        or (low > np.minimum(o, c)).any()
        or (h < np.maximum(o, c)).any()
    ):
        raise ValueError("Invalid observations")


def live_bar(hour: int) -> dict[str, Any]:
    start = ORIGIN_MS + hour * rec.HOUR_MS
    prices = []
    for coin in rec.COINS:
        rows = rec.bybit(f"kline?category=linear&symbol={coin}&interval=60&start={start}&limit=1")
        if len(rows) != 1 or int(rows[0][0]) != start:
            raise ValueError("Awaiting current candle")
        prices.append([float(v) for v in rows[0][1:5]])
    bar = dict(zip("ohlc", np.asarray(prices).T, strict=True))
    bar["f"] = np.zeros(4)  # No end-of-hour settlement yet.
    validate(bar)
    return bar


def prepare(market: dict[str, Any], begin: int, refits: list[int]) -> dict[str, Any]:
    """Only closed observations. D120 expects a rectangular array of UTC days."""
    end = len(market["c"])
    if end < begin or not refits or not 0 < begin:
        raise ValueError("No forward data")
    validate({k: market[k][begin - 1 :] for k in "ohlcf"})
    # Shape-only tail: no refit, decision, target in training, or price uses this tail.
    # score() uses only targets whose exit is at or before the refit.
    padded = {k: np.pad(market[k], ((0, (-end) % 24), (0, 0)), mode="edge") for k in "ohlcf"}
    hours, p, d = rec.score(padded | {"live": market["live"]}, refits)
    hours = rec.recorded(hours[hours < end], begin)
    if not len(hours):
        raise ValueError("No decision")
    # Local index zero is the close just before the first possible position.
    local = hours - begin + 1

    def trim(x: Any) -> Any:
        return np.vstack((x[begin - 1 : end], np.zeros((1, 4))))

    weights = {
        name: rec.exposures(local, trim(p), trim(d), plan, cap)[1:]
        for name, (plan, cap) in rec.PLANS.items()
    }
    return {
        "closed": {k: market[k][begin:end].copy() for k in "ohlcf"},
        "decision": int(hours[-1]) + 1,
        "scores": p[hours[-1]].copy(),
        "sides": d[hours[-1]].copy(),
        "weights": weights,
        "end": end,
        "begin": begin,
    }


def load(path: Path, hour: int) -> dict[str, Any]:
    frozen = rec.load_history(path)
    first = len(frozen["c"])
    if hour < BEGIN or first > BEGIN:
        raise ValueError("History boundary")
    market = rec.add_new_days(frozen, hour)
    validate({k: market[k][first:] for k in "ohlcf"})
    return prepare(market, BEGIN, rec.quarters(rec.START, hour))


def check_joined(frame: dict[str, Any], bar: dict[str, Any]) -> None:
    """A Bybit hour opens at the last close, so a difference means that close was not final."""
    closed = frame["closed"]["c"]
    if len(closed) and (closed[-1] != bar["o"]).any():
        raise ValueError("Last closed candle was not final")


def snapshot(frame: dict[str, Any], bar: dict[str, Any]) -> dict[str, Any]:
    market = {k: np.vstack((frame["closed"][k], bar[k])) for k in "ohlcf"}
    plans = []
    for name, w in frame["weights"].items():
        result = rec.measure(market, w, 0, len(w))
        result.pop("cagr_pct")  # No annualisation of an incomplete window.
        exposure = 0.0 if result["liquidated"] else float(np.abs(w[-1]).sum())
        plans.append({"name": name, "exposure": exposure, **result})
    main = next(iter(frame["weights"].values()))
    changes = np.diff(main, axis=0, prepend=np.zeros((1, 4)))
    gross = np.abs(main).sum(1)
    worst = (
        np.where(
            main > 0, main * (market["l"] / market["o"] - 1), main * (market["h"] / market["o"] - 1)
        ).sum(1)
        - np.abs(changes).sum(1) * rec.COST
    )
    dead = np.flatnonzero((gross > 0) & (1 + worst <= 0.02 * gross))
    stop = int(dead[0]) + 1 if len(dead) else len(main)
    events = []
    for t, q in np.argwhere(np.abs(changes[:stop]) > 1e-12)[-20:][::-1]:
        events.append(
            {
                "at": stamp(frame["begin"] + int(t)),
                "coin": rec.COINS[q],
                "before": float(main[t - 1, q]) if t else 0.0,
                "after": float(main[t, q]),
                "open": float(market["o"][t, q]),
            }
        )
    coins = [
        {
            "coin": coin,
            "score": float(frame["scores"][q]),
            "side": int(frame["sides"][q]),
            "price": float(bar["c"][q]),
            "weight": 0.0 if len(dead) else float(main[-1, q]),
        }
        for q, coin in enumerate(rec.COINS)
    ]
    return {
        "decision": stamp(frame["decision"]),
        "hour": stamp(frame["end"]),
        "coins": coins,
        "plans": plans,
        "events": events,
    }


def curve(frame: dict[str, Any]) -> dict[str, Any]:
    """The main plan at every closed hour, as rec.measure computes it.

    `equity` has one more value than `low`: the worst value of an hour lies between two boundaries.
    """
    market, w = frame["closed"], next(iter(frame["weights"].values()))[:-1]
    o, h, low, c, f = (market[k] for k in "ohlcf")
    fee = np.abs(np.diff(w, axis=0, prepend=0 * w[:1])).sum(1) * rec.COST
    ret = np.vstack((o[1:], c[-1:])) / o - 1  # to the next open; only the last hour has a close
    gain = (w * ret - w * f).sum(1) - fee
    worst = np.where(w > 0, w * (low / o - 1), w * (h / o - 1)).sum(1) - fee
    gross = np.abs(w).sum(1)
    dead = np.flatnonzero((gross > 0) & (1 + worst <= 0.02 * gross))
    if len(dead):
        gain[dead[0]], gain[dead[0] + 1 :], worst[dead[0] + 1 :] = -1, 0, 0
    equity = np.r_[1, np.cumprod(1 + gain)]
    lowest = np.maximum(equity[:-1] * (1 + worst), 0)
    return {
        "start": stamp(frame["begin"]),
        "equity": equity.round(10).tolist(),
        "low": lowest.round(10).tolist(),
    }


def write(folder: Path, report: dict[str, Any], name: str = "d120-paper.json") -> None:
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / f".paper-{os.getpid()}.tmp"
    tmp.write_text(json.dumps(report, allow_nan=False), encoding="utf-8")
    for wait in (0.05, 0.1, 0.2, None):
        try:
            tmp.replace(folder / name)
            return
        except PermissionError:  # Windows refuses while the dashboard is reading the file.
            if wait is None:
                raise
            time.sleep(wait)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--watch", action="store_true")
    args = parser.parse_args()
    frame, drawn = None, None
    while True:
        try:
            hour = current_hour()
            if frame is None or hour != frame["end"]:
                frame = load(args.data / "d120-history.npz", hour)
            at = datetime.now(UTC)
            bar = live_bar(hour)
            try:
                check_joined(frame, bar)
            except ValueError:
                frame = None  # Fetch the closed hours again instead of keeping them for an hour.
                raise
            result = snapshot(frame, bar)
            if current_hour() != hour or (datetime.now(UTC) - at).total_seconds() > 45:
                raise ValueError("Quote too old")
            write(args.out, result | {"at": at.isoformat()})
            if drawn != hour:  # only now is the last closed candle known to be final
                write(args.out, curve(frame), "d120-curve.json")
                drawn = hour
            print(at.isoformat(), "updated", result["decision"], flush=True)
        except (Exception, SystemExit) as exc:
            print(
                datetime.now(UTC).isoformat(),
                "unavailable",
                repr(exc),
                file=sys.stderr,
                flush=True,
            )
            if not args.watch:
                raise
        if not args.watch:
            break
        time.sleep(60)


if __name__ == "__main__":
    main()
