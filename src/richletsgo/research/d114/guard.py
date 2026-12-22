"""Request boundary. Every attempt, retries included, is checked before anything is sent."""

from collections.abc import Iterable
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from richletsgo.marketdata.bybit_public import BybitApiError, BybitPublicClient, Transport

from .contracts import Contract, ContractId
from .rules import FIVE, HOUR, InputError, Market

HOST = "api.bybit.com"
INSTRUMENTS = "/v5/market/instruments-info"
TIERS = "/v5/market/risk-limit"
FUNDING = "/v5/market/funding/history"
PATHS = {"trade": "/v5/market/kline", "mark": "/v5/market/mark-price-kline"}
WIDTHS = {"5": FIVE, "60": HOUR}
PAGE = 1000
# At most 199 hourly settlements fit, so a full 200-row page always means truncation.
FUNDING_SPAN = 199 * HOUR
INVALID_PARAMETER = "retCode 10001:"  # the exchange refuses the symbol itself


class ObservationIncident(Exception):
    """A response left the requested range. Nothing from it is stored; details hold no values."""

    def __init__(self, message: str, details: dict[str, Any]) -> None:
        super().__init__(message)
        self.details = details


class Guard:
    """`symbols` bounds metadata requests; `rounds` bounds every price or funding request."""

    def __init__(self, inner: Transport, market: Market, symbols: Iterable[str] = ()) -> None:
        self.inner = inner
        self.market = market
        self.symbols = frozenset(symbols)
        self.rounds: dict[str, list[Contract]] = {}

    def allow_metadata(self, symbols: Iterable[str]) -> None:
        if self.market.name == "coin":
            raise ValueError("coin metadata symbols are fixed by the D98 design pool")
        self.symbols = frozenset(symbols)

    def allow_prices(self, contracts: Iterable[Contract]) -> None:
        rounds: dict[str, list[Contract]] = {}
        for contract in contracts:
            if contract.id.symbol not in self.symbols:
                raise ValueError("price symbol is not an allowed contract")
            rounds.setdefault(contract.id.symbol, []).append(contract)
        self.rounds = rounds

    def get(self, url: str, timeout: float) -> tuple[int, bytes]:
        u = urlsplit(url)
        pairs = parse_qsl(u.query, keep_blank_values=True)
        p = dict(pairs)
        if u.scheme != "https" or u.netloc != HOST or u.fragment or len(p) != len(pairs):
            raise ValueError("unsupported endpoint")
        if p.pop("category", None) != "linear":
            raise ValueError("linear category only")
        if u.path == INSTRUMENTS:
            self._instruments(p)
        elif u.path == TIERS:
            if set(p) - {"cursor"} != {"symbol"} or p["symbol"] not in self.symbols:
                raise ValueError("not an allowed risk-limit request")
        elif u.path in PATHS.values():
            self._bars(u.path, p)
        elif u.path == FUNDING and self.market.name == "stock":
            self._funding(p)
        else:
            raise ValueError("endpoint forbidden")
        return self.inner.get(url, timeout)

    def _instruments(self, p: dict[str, str]) -> None:
        if self.market.name == "coin":
            if (
                set(p) - {"status"} != {"symbol"}
                or p.get("status", "Closed") != "Closed"
                or p["symbol"] not in self.symbols
            ):
                raise ValueError("coin metadata is requested per design symbol only")
        elif (
            set(p) - {"cursor"} != {"symbolType", "status", "limit"}
            or p["symbolType"] != "stock"
            or p["status"] not in {"Trading", "Closed"}
            or p["limit"] != str(PAGE)
        ):
            raise ValueError("unsupported stock metadata request")

    def _bars(self, path: str, p: dict[str, str]) -> None:
        allowed = {"5", "60"} if self.market.name == "stock" and path == PATHS["trade"] else {"5"}
        if (
            set(p) != {"symbol", "interval", "start", "end", "limit"}
            or p["interval"] not in allowed
            or p["limit"] != str(PAGE)
        ):
            raise ValueError("unsupported kline request")
        width = WIDTHS[p["interval"]]
        start, last = int(p["start"]), int(p["end"])
        if start % width or last % width or not 0 <= last - start < PAGE * width:
            raise ValueError("unaligned or oversized kline page")
        self._range(p["symbol"], start, last + width)

    def _funding(self, p: dict[str, str]) -> None:
        if set(p) != {"symbol", "startTime", "endTime", "limit"} or p["limit"] != "200":
            raise ValueError("unsupported funding request")
        start, last = int(p["startTime"]), int(p["endTime"])
        if not 0 <= last - start < FUNDING_SPAN:
            raise ValueError("oversized funding page")
        self._range(p["symbol"], start, last + 1)

    def _range(self, symbol: str, start: int, end: int) -> None:
        self.market.segment_of(start, end)
        # A page must lie inside one listing round, so a relisted symbol cannot be mixed.
        if not any(
            c.id.launch <= start and (c.delist is None or end <= c.delist)
            for c in self.rounds.get(symbol, [])
        ):
            raise ValueError("range is outside every allowed listing round")


class Client(BybitPublicClient):
    def coin_item(self, symbol: str, *, closed: bool = False) -> list[dict[str, Any]]:
        params = {"category": "linear", "symbol": symbol}
        if closed:
            params["status"] = "Closed"
        rows = _rows(self._get(INSTRUMENTS, params))
        if any(row.get("symbol") != symbol for row in rows):
            raise InputError("instrument response identity mismatch")
        return rows

    def stock_list(self, status: str) -> list[dict[str, Any]]:
        params = {
            "category": "linear",
            "symbolType": "stock",
            "status": status,
            "limit": str(PAGE),
        }
        return self._paged(INSTRUMENTS, params)

    def tiers(self, symbol: str) -> dict[str, Any]:
        """Tiers, or the exchange's own refusal. A transport failure is never absence."""
        try:
            rows = self._paged(TIERS, {"category": "linear", "symbol": symbol})
        except BybitApiError as exc:
            if INVALID_PARAMETER not in str(exc):
                raise  # transport, rate limit or server trouble proves nothing
            return {"rows": [], "refused": str(exc)}
        if any(row.get("symbol") != symbol for row in rows):
            raise InputError("risk-limit response identity mismatch")
        return {"rows": rows, "refused": None}

    def _paged(self, path: str, params: dict[str, str]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        cursor = ""
        seen = {""}
        while True:
            result = self._get(path, params | ({"cursor": cursor} if cursor else {}))
            rows.extend(_rows(result))
            cursor = str(result.get("nextPageCursor") or "")
            if not cursor:
                return rows
            if cursor in seen:
                raise InputError(f"{path} cursor loop")
            seen.add(cursor)

    def bars(
        self, kind: str, contract: ContractId, interval: str, start: int, last: int
    ) -> tuple[list[list[str]], int]:
        """Rows by start time and the number of identical duplicates dropped."""
        params = {
            "category": "linear",
            "symbol": contract.symbol,
            "interval": interval,
            "start": str(start),
            "end": str(last),
            "limit": str(PAGE),
        }
        result = self._history(PATHS[kind], params)
        if result.get("symbol", contract.symbol) != contract.symbol:
            raise InputError("kline response identity mismatch")
        rows = [list(map(str, row)) for row in result["list"]]
        return self._inside(contract, PATHS[kind], params, rows, start, last, WIDTHS[interval])

    def funding(self, contract: ContractId, start: int, last: int) -> tuple[list[list[str]], int]:
        params = {
            "category": "linear",
            "symbol": contract.symbol,
            "startTime": str(start),
            "endTime": str(last),
            "limit": "200",
        }
        raw = self._history(FUNDING, params)["list"]
        if any(row.get("symbol") != contract.symbol for row in raw):
            raise InputError("funding response identity mismatch")
        if len(raw) >= 200:
            raise InputError("funding page may be truncated")
        rows = [[str(r["fundingRateTimestamp"]), str(r["fundingRate"])] for r in raw]
        return self._inside(contract, FUNDING, params, rows, start, last, 1)

    def _history(self, path: str, params: dict[str, str]) -> dict[str, Any]:
        """An empty page is asked again; still empty is returned and the audit decides."""
        for attempt in range(self._policy.max_attempts):
            if attempt:
                self._sleep(self._policy.backoff_seconds * 2 ** (attempt - 1))
            result = self._get(path, params)
            if _rows(result):
                break
        return result

    @staticmethod
    def _inside(
        contract: ContractId,
        path: str,
        params: dict[str, str],
        rows: list[list[str]],
        start: int,
        last: int,
        width: int,
    ) -> tuple[list[list[str]], int]:
        times = [int(row[0]) for row in rows]
        if any(not start <= t <= last or (t - start) % width for t in times):
            raise ObservationIncident(
                f"{path} returned times outside the request",
                {
                    "contract": contract.text(),
                    "path": path,
                    "params": params,
                    "first": min(times),
                    "last": max(times),
                },
            )
        unique: dict[int, list[str]] = {}
        for at, row in zip(times, rows, strict=True):
            if unique.setdefault(at, row) != row:
                raise InputError(f"conflicting duplicate rows for {contract.text()}")
        return [unique[t] for t in sorted(unique)], len(rows) - len(unique)


def _rows(result: dict[str, Any]) -> list[Any]:
    rows = result.get("list")
    if not isinstance(rows, list):
        raise InputError("missing response rows")
    return rows
