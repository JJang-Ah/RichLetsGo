"""Collection plans and resumable pages. Selection decides which contracts are ever priced."""

from collections.abc import Iterable, Mapping
from typing import Any

from richletsgo.backtest.codec import encode
from richletsgo.marketdata.bybit_public import BybitApiError

from .contracts import Contract, ContractId
from .evidence import Evidence
from .guard import FUNDING_SPAN, PAGE, Client, ObservationIncident
from .rules import DAY, EMA_BARS, FIVE, HOUR, WEEK, InputError, Market, Span, ceil_to, merge
from .store import Store

Weeks = Mapping[ContractId, list[tuple[int, int]]]
SERIES_WIDTH = {"trade5": ("trade", "5", FIVE), "trade60": ("trade", "60", HOUR)}


def lifetime(contract: Contract, span: Span, width: int) -> Span:
    """Whole bars of the round inside `span`; the partial listing and final bars are left out."""
    end = span[1] if contract.delist is None else min(span[1], contract.delist // width * width)
    return max(span[0], ceil_to(contract.begin, width)), end


def signal_spans(
    market: Market, contract: Contract, weeks: list[tuple[int, int]], evidence: Evidence
) -> list[Span]:
    """Five-minute bars for the selected weeks and the history their EMA needs."""
    spans = []
    for index, week in weeks:
        segment = market.segments[index]
        # Stock EMAs need 20 regular sessions, so the whole preparation window is taken. The first
        # traded hour is left out: its five-minute bars start only with the first trade (A9-1).
        start = (
            max(segment.data[0], ceil_to(contract.begin, HOUR) + HOUR)
            if market.name == "stock"
            else _coin_start(contract, week, segment.data[0], evidence)
        )
        end = min(week + WEEK, segment.trade[1])
        spans.append(lifetime(contract, (start, end), FIVE))
    return merge(spans)


def _coin_start(contract: Contract, week: int, floor: int, evidence: Evidence) -> int:
    floor = max(floor, ceil_to(contract.begin, HOUR))
    start = week - WEEK
    while start > floor:
        whole = sum(
            not evidence.touches_halt(contract.id, hour, hour + HOUR)
            for hour in range(start, week, HOUR)
        )
        if whole >= EMA_BARS:
            break
        start -= DAY
    return max(start, floor)


def hourly_spans(market: Market, contract: Contract) -> list[Span]:
    return merge([lifetime(contract, segment.data, HOUR) for segment in market.segments])


def trade_spans(market: Market, contract: Contract, weeks: list[tuple[int, int]]) -> list[Span]:
    """Evaluated parts of the selected weeks; settlements are needed only here."""
    return merge(
        [
            lifetime(
                contract,
                (
                    max(week, market.segments[index].trade[0]),
                    min(week + WEEK, market.segments[index].trade[1]),
                ),
                FIVE,
            )
            for index, week in weeks
        ]
    )


def funding_spans(market: Market, contract: Contract, weeks: list[tuple[int, int]]) -> list[Span]:
    """From the start of each allowed window, so the settlements before W are present."""
    spans = []
    for index, week in weeks:
        segment = market.segments[index]
        end = min(week + WEEK, segment.trade[1])
        if contract.delist is not None:
            end = min(end, contract.delist)
        spans.append((max(segment.data[0], contract.id.launch), end))
    return merge(spans)


def pages(spans: Iterable[Span], size: int, width: int) -> list[Span]:
    """[(first, last)] inclusive request bounds."""
    result = []
    for start, end in spans:
        cursor = start
        while cursor < end:
            stop = min(cursor + size * width, end)
            result.append((cursor, stop - width))
            cursor = stop
    return result


class Collector:
    def __init__(self, store: Store, client: Client, *, refresh: bool = False) -> None:
        self.store = store
        self.client = client
        self.refresh = refresh

    def bars(self, series: str, contract: Contract, spans: list[Span]) -> None:
        for first, last in pages(spans, PAGE, SERIES_WIDTH[series][2]):
            self.bar_page(series, contract.id, first, last)

    def bar_page(self, series: str, contract: ContractId, first: int, last: int) -> None:
        kind, interval, width = SERIES_WIDTH[series]
        expected = (last - first) // width + 1
        self._page(
            series,
            contract,
            (first, last),
            expected,
            lambda: self.client.bars(kind, contract, interval, first, last),
            None,
        )

    def funding(self, contract: Contract, spans: list[Span]) -> None:
        for first, last in pages(spans, FUNDING_SPAN, 1):
            self._page(
                "funding",
                contract.id,
                (first, last),
                None,
                lambda a=first, b=last: self.client.funding(contract.id, a, b),
                None,
            )

    def marks(self, contract: Contract, times: list[int]) -> None:
        """Only the five-minute mark bar that starts at each settlement is kept."""
        if any(t % FIVE for t in times):
            raise InputError(f"{contract.id.text()} settles off the five-minute grid")
        index = 0
        while index < len(times):
            first = times[index]
            wanted = [t for t in times[index : index + PAGE] if t < first + PAGE * FIVE]
            index += len(wanted)
            self._page(
                "mark5",
                contract.id,
                (first, wanted[-1]),
                len(wanted),
                lambda a=first, b=wanted[-1]: self.client.bars("mark", contract.id, "5", a, b),
                frozenset(wanted),
            )

    def probe(self, contract: Contract, spans: list[Span], evidence: Evidence) -> None:
        """The oldest page decides whether the exchange still serves this history (M2-15 A13)."""
        first, last = pages(spans, PAGE, FIVE)[0]
        self.bar_page("trade5", contract.id, first, last)
        found = self.store.times("trade5", contract.id, first, last + FIVE)
        start = found[0] if found else last + FIVE
        if not all(evidence.halted(contract.id, t, t + FIVE) for t in range(first, start, FIVE)):
            self.store.log({"event": "history_unavailable", "contract": contract.id.text()})
            raise InputError(
                f"{contract.id.text()} five-minute history does not reach {first}; stopped"
            )

    def _page(
        self,
        series: str,
        contract: ContractId,
        bounds: Span,
        expected: int | None,
        request: Any,
        keep: frozenset[int] | None,
    ) -> None:
        key = encode([series, contract.symbol, contract.launch, *bounds])
        done = self.store.page(key)
        if done is not None and not (
            self.refresh and expected is not None and done["rows"] < expected
        ):
            return
        try:
            rows, duplicates = request()
        except ObservationIncident as exc:
            self.store.log({"event": "observation_incident", "page": key, **exc.details})
            raise
        except Exception as exc:
            reason = str(exc) if isinstance(exc, BybitApiError) else ""
            self.store.log(
                {"event": "failed", "page": key, "error": type(exc).__name__, "reason": reason}
            )
            raise
        finally:
            self.client.attempts.clear()
            self.client.requests.clear()
        kept = rows if keep is None else [r for r in rows if int(r[0]) in keep]
        self.store.put(
            series,
            contract,
            kept,
            key,
            {
                "series": series,
                "contract": contract.text(),
                "first": bounds[0],
                "last": bounds[1],
                "received": len(rows),
                "rows": len(kept),
                "expected": expected,
                "duplicates": duplicates,
            },
        )
