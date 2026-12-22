"""AB-2015 shared rules: cost scenarios and the comparison metrics of both candidates."""

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

CASH = Decimal(10_000)
YEARS = 11
ZERO = Decimal(0)


@dataclass(frozen=True)
class Costs:
    fee: Decimal
    slippage: Decimal
    funding_day: Decimal

    @property
    def trade(self) -> Decimal:
        return self.fee + self.slippage


SCENARIOS = {
    "base": Costs(Decimal("0.00055"), Decimal("0.0015"), Decimal("0.0003")),
    "no_cost": Costs(ZERO, ZERO, ZERO),
    "no_funding": Costs(Decimal("0.00055"), Decimal("0.0015"), ZERO),
    "slippage_025": Costs(Decimal("0.00055"), Decimal("0.0025"), Decimal("0.0003")),
}


@dataclass
class Day:
    """One session after its costs. Notionals are absolute USD amounts."""

    day: str
    equity: Decimal
    traded: Decimal = ZERO
    exposure: Decimal = ZERO  # notional held overnight, or the intraday entry total for B
    cash: Decimal = ZERO
    fills: int = 0
    fee: Decimal = ZERO
    slippage: Decimal = ZERO
    funding: Decimal = ZERO


def ledger_text(days: Sequence[Day]) -> str:
    return "date,equity\n" + "".join(f"{d.day},{d.equity}\n" for d in days)


def summarize(days: Sequence[Day], start: Decimal = CASH, years: int = YEARS) -> dict[str, object]:
    """Metrics of AB-2015 "common". 15% and 20% are compared without roots, so equality holds."""
    peak, peak_day, worst = start, "start", (ZERO, "start", "start")
    drawdown_ok, prior = True, start
    returns: list[tuple[Decimal, str]] = []
    by_year: dict[str, dict[str, Decimal]] = {}
    turnover = ZERO
    for d in days:
        year = by_year.setdefault(d.day[:4], {"open": prior, "turnover": ZERO, "fills": ZERO})
        if prior > 0:
            returns.append((d.equity / prior - 1, d.day))
            turned = d.traded / 2 / prior
            turnover += turned
            year["turnover"] += turned
        year["close"], year["fills"] = d.equity, year["fills"] + d.fills
        if d.equity > peak:
            peak, peak_day = d.equity, d.day
        drawdown_ok &= d.equity >= peak * Decimal("0.8")
        worst = max(worst, (1 - d.equity / peak, peak_day, d.day), key=lambda w: w[0])
        prior = d.equity
    final = days[-1].equity
    ruined = any(d.equity <= 0 for d in days)
    cagr = None if ruined else (final / start) ** (Decimal(1) / years) - 1
    cagr_ok = not ruined and final >= start * Decimal("1.15") ** years
    worst_day = min(returns)
    held = [d.exposure / d.equity for d in days if d.equity > 0]
    return {
        "final_equity": f"{final:.6f}",
        "cagr": None if cagr is None else round(float(cagr), 6),
        "max_drawdown": round(float(worst[0]), 6),
        "drawdown_peak": worst[1],
        "drawdown_trough": worst[2],
        "cagr_at_least_15pct": cagr_ok,
        "drawdown_at_most_20pct": drawdown_ok,
        "both": cagr_ok and drawdown_ok,
        "worst_day": {"day": worst_day[1], "return": round(float(worst_day[0]), 6)},
        "fills": sum(d.fills for d in days),
        "round_trip_turnover": round(float(turnover), 4),
        "costs": {k: f"{sum(getattr(d, k) for d in days):.4f}" for k in COST_KINDS},
        "exposure_mean": round(float(sum(held, ZERO) / len(held)), 6) if held else None,
        "exposure_max": round(float(max(held)), 6) if held else None,
        "lowest_cash_ratio": round(
            float(min((d.cash / d.equity for d in days if d.equity > 0), default=ZERO)), 6
        ),
        "years": {
            y: {
                "return": round(float(v["close"] / v["open"] - 1), 6) if v["open"] > 0 else None,
                "fills": int(v["fills"]),
                "round_trip_turnover": round(float(v["turnover"]), 4),
            }
            for y, v in by_year.items()
        },
        "ledger_sha256": hashlib.sha256(ledger_text(days).encode()).hexdigest(),
    }


COST_KINDS = ("fee", "slippage", "funding")
