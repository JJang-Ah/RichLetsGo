"""D120 forward record: score four coins with the frozen rule and measure it. Places no orders.

The rule is fixed in docs/tasks/M2-21-d120-verify-and-record.md. Everything is computed from
public prices, so running it later gives the same answer and nothing has to stay running.
Needs numpy, which is not a dependency of the trader.

python tools/d120_record.py                      # record since 2026-12-24 (needs the network)
python tools/d120_record.py --since 2023-01-01 --offline   # replay the stored history
"""

import argparse
import hashlib
import json
import time
import urllib.request
from pathlib import Path
from typing import Any

import numpy as np

COINS = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT")
ORIGIN = np.datetime64("2017-08-18")
START = "2026-12-24"
HISTORY_SHA256 = "a0dbe1b4ab056d43b42daa218939911fe9e5d99c1242ad8d9507d5ff7bd95f48"
HOUR_MS = 3_600_000
COST = 0.00075  # per side
HOLD = 24  # hours; one decision every 4 hours, so six decisions overlap
WARMUP_DAYS = 61
NO_LIMIT = float("inf")
# name: ((score >= 80, >= 90, >= 97) as multiples of equity, limit per coin)
# the largest of the three is also the cap on all coins together
PLANS = {
    "97+ x0.72 (main)": ((0.0, 0.0, 0.72), NO_LIMIT),
    "97+ x0.72, coin x0.36": ((0.0, 0.0, 0.72), 0.36),
    "97+ x3": ((0.0, 0.0, 3.0), NO_LIMIT),
    "80/90/97 x1/2/3": ((1.0, 2.0, 3.0), NO_LIMIT),
}


def hours_since_origin(day: str) -> int:
    return int((np.datetime64(day) - ORIGIN).astype(int)) * 24


# --- indicators -----------------------------------------------------------------------------


def ema(x: Any, n: float) -> Any:
    a, s, out = 2 / (n + 1), float(x[0]), np.empty_like(x)
    for i, v in enumerate(x.tolist()):
        s += a * (v - s)
        out[i] = s
    return out


def mean_and_deviation(x: Any, n: int) -> tuple[Any, Any]:
    """Mean and standard deviation of the last n values, from those n values alone.

    The deviation is infinite where the price never moved, so rounding cannot cause an entry.
    """
    window = np.lib.stride_tricks.sliding_window_view(x, n)
    mean, dev = np.full(len(x), np.nan), np.full(len(x), np.nan)
    mean[n - 1 :] = window.mean(1)
    dev[n - 1 :] = np.where(window.max(1) == window.min(1), np.inf, window.std(1))
    return mean, dev


def rolling_max(x: Any, n: int) -> Any:
    out = np.full(len(x), np.nan)
    out[n - 1 :] = np.lib.stride_tricks.sliding_window_view(x, n).max(1)
    return out


def rsi(c: Any, n: int) -> Any:
    d = np.diff(c, prepend=c[0])
    up, down = ema(np.maximum(d, 0), 2 * n - 1), ema(np.maximum(-d, 0), 2 * n - 1)
    return 100 * up / np.maximum(up + down, 1e-12)


def lag(x: Any, k: int) -> Any:
    return np.r_[np.full(k, np.nan), x[:-k]]


def stateful(enter: Any, exit_long: Any, exit_short: Any) -> Any:
    pos, out = 0, np.zeros(len(enter))
    rows = zip(enter.tolist(), exit_long.tolist(), exit_short.tolist(), strict=True)
    for i, (e, xl, xs) in enumerate(rows):
        if (pos == 1 and xl) or (pos == -1 and xs):
            pos = 0
        pos = e or pos
        out[i] = pos
    return out


def signals(h: Any, low: Any, c: Any) -> Any:
    """24 long/short/flat signals decided at each close, one coin."""
    out = [np.nan_to_num(np.sign(c / lag(c, k) - 1)) for k in (24, 72, 168, 336, 720)]
    out += [np.sign(ema(c, a) - ema(c, b)) for a, b in ((24, 96), (48, 192), (120, 480))]
    for a, b in ((48, 24), (120, 48), (240, 120), (480, 240)):
        top, bottom = lag(rolling_max(h, a), 1), -lag(rolling_max(-low, a), 1)
        near_top, near_bottom = lag(rolling_max(h, b), 1), -lag(rolling_max(-low, b), 1)
        enter = np.where(c > top, 1, np.where(c < bottom, -1, 0))
        out.append(stateful(enter, c < near_bottom, c > near_top))
    for a in (24, 96):
        mean, dev = mean_and_deviation(c, a)
        for k in (1.5, 2, 2.5):
            enter = np.where(c < mean - k * dev, 1, np.where(c > mean + k * dev, -1, 0))
            out.append(stateful(enter, c >= mean, c <= mean))
    for a, k in ((14, 25), (14, 30), (48, 35), (48, 40)):
        r = rsi(c, a)
        enter = np.where(r < k, 1, np.where(r > 100 - k, -1, 0))
        out.append(stateful(enter, r >= 50, r <= 50))
    trend, r = np.nan_to_num(np.sign(c / lag(c, 720) - 1)), rsi(c, 14)
    for k in (30, 40):
        enter = np.where((r < k) & (trend > 0), 1, np.where((r > 100 - k) & (trend < 0), -1, 0))
        out.append(stateful(enter, r >= 60, r <= 40))
    return np.array(out, np.float32).T


def market_states(c: Any) -> Any:
    """BTC state per day from earlier closes only: 0-5, or -1 while warming up."""
    daily, days = c[23::24], len(c) // 24
    r = np.diff(np.log(daily), prepend=np.nan)
    state, vol = np.full(days, -1), np.full(days, np.nan)
    for i in range(31, days):
        w = r[i - 30 : i]
        vol[i] = w.std()
        if i > 60:
            z = w.sum() / (vol[i] * 30**0.5)
            trend = 0 if z > 0.5 else 2 if z < -0.5 else 1
            state[i] = trend * 2 + int(vol[i] > np.nanmedian(vol[31:i]))
    return state


def features(h: Any, low: Any, c: Any, funding: Any) -> tuple[Any, Any]:
    """(coin, hour, feature) and the 24-hour volatility used to scale the training target."""
    r = np.diff(np.log(c), axis=0, prepend=np.log(c[:1]))

    def total(x: Any, k: int) -> Any:
        s = np.cumsum(x, 0)
        return s - np.r_[np.zeros((k, 4)), s[:-k]]

    fast = np.sqrt(np.maximum(total(r * r, 168) / 168, 1e-12))
    slow = np.sqrt(np.maximum(total(r * r, 720) / 720, 1e-12))
    state = np.repeat(market_states(c[:, 0]), 24)[: len(c)]
    known_funding = np.r_[np.zeros((1, 4)), funding[:-1]]
    ret = {k: total(r, k) / slow / k**0.5 for k in (24, 72, 168, 720)}
    out = []
    for q in range(4):
        extra = [ret[k][:, q] for k in ret]
        extra += [fast[:, q] / slow[:, q] - 1, total(known_funding, 72)[:, q] * 1000]
        extra += [ret[24][:, 0], ret[168][:, 0]] + [(state == g) * 1.0 for g in range(6)]
        tail = np.clip(np.nan_to_num(np.array(extra).T), -5, 5)
        out.append(np.c_[signals(h[:, q], low[:, q], c[:, q]), tail].astype(np.float32))
    return np.array(out), fast * 24**0.5


# --- model ----------------------------------------------------------------------------------


def fit_stumps(x: Any, y: Any, rounds: int = 60, rate: float = 0.1, bins: int = 16) -> list[Any]:
    """Boosted one-split trees on quantile bins."""
    cols, least = x.shape[1], len(y) * 0.02
    grid = np.linspace(0, 1, bins + 1)[1:-1]
    cuts = [np.unique(np.quantile(x[:, j], grid)) for j in range(cols)]
    code = [np.searchsorted(cuts[j], x[:, j], side="left") for j in range(cols)]
    count = [np.cumsum(np.bincount(code[j], minlength=bins)) for j in range(cols)]
    pred, model = np.full(len(y), y.mean()), [y.mean()]
    for _ in range(rounds):
        err = y - pred
        total, best = err.sum(), None
        for j in range(cols):
            m = len(cuts[j])
            left, a = np.cumsum(np.bincount(code[j], err, bins))[:m], count[j][:m]
            b = len(y) - a
            ok = (a > least) & (b > least)
            if not ok.any():
                continue
            gain = left**2 / np.maximum(a, 1) + (total - left) ** 2 / np.maximum(b, 1)
            i = int(np.where(ok, gain, -1).argmax())
            if gain[i] > (best[0] if best else 0):
                best = (gain[i], j, i, rate * left[i] / a[i], rate * (total - left[i]) / b[i])
        if best is None:
            break
        _, j, i, low, high = best
        pred += np.where(code[j] <= i, low, high)
        model.append((j, cuts[j][i], low, high))
    return model


def predict_stumps(model: list[Any], x: Any) -> Any:
    out = np.full(len(x), model[0])
    for j, cut, low, high in model[1:]:
        out += np.where(x[:, j] <= cut, low, high)
    return out


def score(market: dict[str, Any], refits: list[int]) -> tuple[Any, Any, Any]:
    """Decision hours, score 0-100 and direction. Each refit sees only answers known by then."""
    o, c, live = market["o"], market["c"], market["live"]
    n = len(c)
    x, vol = features(market["h"], market["l"], c, market["f"])
    hours = np.arange(24 * WARMUP_DAYS - 1, n, 4)
    target = np.full((n, 4), np.nan)
    target[: n - 1 - HOLD] = o[1 + HOLD :] / o[1 : n - HOLD] - 1
    points, direction = np.zeros((n, 4)), np.zeros((n, 4))
    edges = [e for e in refits if e < n] + [n]
    for a, b in zip(edges[:-1], edges[1:], strict=True):
        known = hours[hours + 1 + HOLD <= a]
        rows = [known[known >= live[q]] for q in range(4)]
        train = np.concatenate([x[q][rows[q]] for q in range(4)])
        y = np.concatenate([np.clip(target[rows[q], q] / vol[rows[q], q], -4, 4) for q in range(4)])
        mu, sd = train.mean(0), train.std(0) + 1e-6
        z = (train - mu) / sd
        ridge = z.T @ z + 0.05 * len(z) * np.eye(z.shape[1])
        w = np.linalg.solve(ridge, z.T @ (y - y.mean()))
        trees = fit_stumps(train, y)
        p1, p2 = z @ w + y.mean(), predict_stumps(trees, train)
        s1, s2 = p1.std() + 1e-9, p2.std() + 1e-9
        seen = np.sort(np.abs(p1 / s1 + p2 / s2))
        now = hours[(hours >= a) & (hours < b)]
        for q in range(4):
            t = now[now >= live[q]]
            if len(t):
                row = x[q][t]
                p = ((row - mu) / sd @ w + y.mean()) / s1 + predict_stumps(trees, row) / s2
                direction[t, q] = np.sign(p)
                points[t, q] = np.searchsorted(seen, np.abs(p)) / len(seen) * 100
    return hours[hours >= edges[0]], points, direction


# --- positions and results ------------------------------------------------------------------


def recorded(hours: Any, begin: int) -> Any:
    """Decisions that count: the first is the close at which hour `begin` opens."""
    return hours[hours >= begin - 1]


def exposures(
    hours: Any,
    points: Any,
    direction: Any,
    plan: tuple[float, float, float],
    coin_limit: float = NO_LIMIT,
) -> Any:
    """Signed multiples of equity held during each hour, entered at the next open."""
    p, cap, n = points[hours], max(plan), len(points)
    size = np.where(p >= 97, plan[2], np.where(p >= 90, plan[1], np.where(p >= 80, plan[0], 0.0)))
    want = size * direction[hours]
    want /= np.maximum(np.abs(want).sum(1) / cap, 1)[:, None]
    want = np.clip(want, -coin_limit, coin_limit)
    parts = HOLD // 4
    held = sum(np.r_[np.zeros((j, 4)), want][: len(want)] for j in range(parts)) / parts
    out = np.zeros((n, 4))
    for j in range(4):
        t = hours + 1 + j
        out[t[t < n]] = held[t < n]
    return out


def measure(market: dict[str, Any], w: Any, a: int, b: int) -> dict[str, Any]:
    o, h, low, f = (market[k] for k in "ohlf")
    ret = np.zeros_like(o)
    ret[:-1] = o[1:] / o[:-1] - 1
    ret[-1] = market["c"][-1] / o[-1] - 1
    fee = (np.abs(np.diff(w, axis=0, prepend=0 * w[:1])) * COST).sum(1)[a:b]
    x = (w * ret - w * f).sum(1)[a:b] - fee
    held = w[a:b]
    worst = np.where(held > 0, held * (low / o - 1)[a:b], held * (h / o - 1)[a:b]).sum(1) - fee
    gross = np.abs(held).sum(1)
    dead = np.flatnonzero((gross > 0) & (1 + worst <= 0.02 * gross))
    if len(dead):
        x[dead[0]], x[dead[0] + 1 :] = -1, 0
    equity = np.cumprod(1 + x)
    before = np.r_[1, equity[:-1]]
    peak = np.maximum.accumulate(before)
    drawdown = max(
        float((1 - np.maximum(before * (1 + worst), 0) / peak).max()),
        float((1 - equity / np.maximum.accumulate(np.r_[1, equity])[1:]).max()),
    )
    on, trades = np.flatnonzero(gross > 0), []
    if len(dead):
        on = on[on <= dead[0]]
    if len(on):
        for run in np.split(on, np.flatnonzero(np.diff(on) > 24) + 1):
            trades.append(float(np.prod(1 + x[run[0] : run[-1] + 2]) - 1))
    return {
        "total_pct": round(float(equity[-1] - 1) * 100, 2),
        "cagr_pct": round(float(max(equity[-1], 0) ** (8760 / len(x)) - 1) * 100, 1),
        "mdd_pct": round(drawdown * 100, 2),
        "chances": len(trades),
        "won": sum(t > 0 for t in trades),
        "liquidated": bool(len(dead)),
    }


# --- data -----------------------------------------------------------------------------------


def load_history(path: Path) -> dict[str, Any]:
    if hashlib.sha256(path.read_bytes()).hexdigest() != HISTORY_SHA256:
        raise SystemExit(f"{path} is not the frozen D120 history")
    with np.load(path) as z:
        return {k: z[k] for k in z.files}


def bybit(path: str) -> list[Any]:
    request = urllib.request.Request(
        f"https://api.bybit.com/v5/market/{path}", headers={"User-Agent": "python"}
    )
    for attempt in range(5):
        try:
            with urllib.request.urlopen(request, timeout=20) as reply:
                body = json.load(reply)
            if body["retCode"] == 0:
                rows: list[Any] = body["result"]["list"]
                return rows
        except OSError:
            pass
        time.sleep(1 + attempt)
    raise SystemExit(f"Bybit did not answer: {path}")


def check_settlements(coin: str, times: list[int], start: int, stop: int) -> None:
    """Stop unless the funding settlements in (start, stop] look complete. Both are 00:00 UTC.

    Every schedule Bybit uses (1, 2, 4 or 8 hours) settles at 00, 08 and 16 UTC. Missing
    settlements look like a slower schedule, so a run of equal gaps that is slower than the run
    before or after it must last a day. A real slowdown in the last day stops the record until
    that day has passed. Not found, because a real schedule looks the same: settlements missing
    at a perfectly even pace for a whole day, or missing so that a change only seems later.
    """
    step, problem = 8 * HOUR_MS, ""
    if any(t % HOUR_MS or not start < t <= stop for t in times):
        problem = "a settlement at an unexpected time"
    elif len(set(times)) != len(times):
        problem = "a repeated settlement"
    elif not set(range(start + step, stop + 1, step)) <= set(times):
        problem = "a missing 00/08/16 UTC settlement"
    else:
        # the frozen history ends on an 8-hour schedule, so that much is known before `start`
        points = [*range(start - 24 * HOUR_MS, start, step), start, *sorted(times)]
        gaps = np.diff(points)
        edges = [0, *(np.flatnonzero(np.diff(gaps)) + 1).tolist(), len(gaps)]
        pace = [int(gaps[i]) for i in edges[:-1]]
        for i, gap in enumerate(pace):
            begin, end = points[edges[i]], points[edges[i + 1]]
            beside = pace[max(i - 1, 0) : i] + pace[i + 1 : i + 2]
            if end - begin < 24 * HOUR_MS and any(gap > other for other in beside):
                problem = f"a possible hole after {np.datetime64(begin, 'ms')} UTC"
                break
    if problem:
        raise SystemExit(f"Bybit funding for {coin} has {problem}; nothing recorded")


def add_new_days(market: dict[str, Any], end: int) -> dict[str, Any]:
    """Append whole UTC days up to hour `end` from Bybit's public endpoints."""
    first = len(market["c"])
    n, origin = end - first, int(ORIGIN.astype("datetime64[ms]").astype("int64"))
    if n <= 0:
        return market
    new = {k: np.full((n, 4), np.nan) for k in "ohlc"} | {"f": np.zeros((n, 4))}
    start, stop = origin + first * HOUR_MS, origin + end * HOUR_MS
    for q, coin in enumerate(COINS):
        base = f"category=linear&symbol={coin}"
        for a in range(start, stop, 1000 * HOUR_MS):
            b = min(a + 1000 * HOUR_MS, stop)
            for row in bybit(f"kline?{base}&interval=60&start={a}&end={b - 1}&limit=1000"):
                i = (int(row[0]) - start) // HOUR_MS
                for j, k in enumerate("ohlc"):
                    new[k][i, q] = float(row[1 + j])
        settled = []
        # 100 hours never holds more than 200 settlements, even at hourly funding
        for a in range(start, stop, 100 * HOUR_MS):
            b = min(a + 100 * HOUR_MS, stop)
            for item in bybit(f"funding/history?{base}&startTime={a + 1}&endTime={b}&limit=200"):
                settled.append((int(item["fundingRateTimestamp"]), float(item["fundingRate"])))
        check_settlements(coin, [t for t, _ in settled], start, stop)
        for t, rate in settled:
            # settled at the end of the hour before its timestamp
            new["f"][(t - start) // HOUR_MS - 1, q] = rate
    if any(np.isnan(new[k]).any() for k in "ohlc"):
        raise SystemExit("Bybit returned missing hours; nothing recorded")
    return {k: np.r_[market[k], new[k]] for k in "ohlcf"} | {"live": market["live"]}


def quarters(since: str, until_hour: int) -> list[int]:
    """Refit hours: every calendar quarter from the one containing `since`."""
    year, month = int(since[:4]), (int(since[5:7]) - 1) // 3 * 3 + 1
    out = []
    while (hour := hours_since_origin(f"{year}-{month:02d}-01") - 1) < until_hour:
        out.append(hour)
        year, month = (year + 1, 1) if month == 10 else (year, month + 3)
    return out


def main() -> None:
    root = Path(__file__).resolve().parents[1]
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--data", type=Path, default=root / "data/backtest/market_data")
    p.add_argument("--since", default=START)
    p.add_argument("--offline", action="store_true", help="use only the stored history")
    a = p.parse_args()
    market = load_history(a.data / "d120-history.npz")
    if not a.offline:
        today = np.datetime64(int(time.time()), "s").astype("datetime64[D]")
        market = add_new_days(market, hours_since_origin(str(today)))
    begin, end = hours_since_origin(a.since), len(market["c"])
    if end <= begin:
        raise SystemExit(f"no complete UTC day since {a.since} yet")
    hours, points, direction = score(market, quarters(a.since, end))
    print(
        f"{a.since} to {ORIGIN + np.timedelta64(end // 24 - 1, 'D')} ({(end - begin) // 24} days)"
    )
    hours = recorded(hours, begin)
    print("decisions", len(hours), "| 97+ calls", int((points[hours] >= 97).sum()))
    for name, (plan, coin_limit) in PLANS.items():
        w = exposures(hours, points, direction, plan, coin_limit)
        print(f"{name:22}", json.dumps(measure(market, w, begin, end)))
    last = hours[-1]
    for q, coin in enumerate(COINS):
        side = "long" if direction[last, q] > 0 else "short"
        print(f"latest {coin} score {points[last, q]:.1f} {side}")


if __name__ == "__main__":
    main()
