"""Dashboard read model over the Trader's SQLite file (M5-01, D105).

Opens a fresh `mode=ro` connection per snapshot, so the dashboard can never write and
never holds a lock across requests; WAL lets it read while the Trader commits. Every
SELECT of one snapshot runs inside a single read transaction, so a screen never mixes
rows from before and after a Trader commit (orders from one moment, books from the
next). Unresolved orders (UNKNOWN, open, partially booked) are always shown; only
settled history is cut to the newest rows. Rows are
decoded with the storage codec (allow-listed domain types only) and mapped to display
records. Figures the Trader does not persist yet (equity history, limit usage, marks)
stay None and render as "-" rather than as invented numbers.
"""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from richletsgo.domain.clock import trading_day_start
from richletsgo.portfolio.models import StrategyBook
from richletsgo.risk.equity import AccountSnapshot, EquityTracker, TrackerState
from richletsgo.risk.pause import PauseKind, PauseState
from richletsgo.risk.records import DecisionRecord
from richletsgo.storage.codec import EPOCH, decode
from richletsgo.storage.contracts import FillRecord
from richletsgo.storage.sqlite import open_readonly

from .source import (
    Decision,
    EquityPoint,
    Fill,
    LogEntry,
    Order,
    Overview,
    Position,
    Snapshot,
    SourceUnavailable,
)

PURPOSES = {"E": "진입", "X": "청산", "P": "보호", "ATTACHED_SL": "손절"}
ROWS = 200  # newest settled rows per screen; older history belongs to reports, not the live view

# Most severe account-wide pause wins the headline; the rest become reasons.
SEVERITY = (
    (PauseKind.HALTED, "HALTED"),
    (PauseKind.ENTRY_PAUSED_SYSTEM, "ENTRY_PAUSED_SYSTEM"),
    (PauseKind.ENTRY_PAUSED_DAILY, "ENTRY_PAUSED_RISK"),
    (PauseKind.ENTRY_PAUSED_MANUAL, "ENTRY_PAUSED_MANUAL"),
)


def _side(qty: Decimal) -> str:
    return "Buy" if qty > 0 else "Sell"


class SqliteSource:
    def __init__(self, path: Path, environment: str, *, ai_mode: str = "disabled") -> None:
        self.path, self.environment, self.ai_mode = path, environment, ai_mode

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        if not self.path.is_file():
            raise SourceUnavailable(f"database file not found: {self.path}")
        try:
            connection = open_readonly(self.path)
        except sqlite3.Error as error:
            raise SourceUnavailable("database cannot be opened read-only") from error
        with closing(connection):
            # Deferred BEGIN: a read snapshot, no write lock (WAL readers never block the Trader).
            connection.execute("BEGIN")
            try:
                meta = dict(connection.execute("SELECT key, value FROM meta").fetchall())
                if meta.get("environment") != self.environment:
                    raise SourceUnavailable("database environment does not match the dashboard")
                yield connection
            finally:
                connection.rollback()

    def snapshot(self, *, history: bool = False) -> Snapshot:
        with self._connect() as c:
            account = str(c.execute("SELECT value FROM meta WHERE key='account_id'").fetchone()[0])
            rows = self._rows(c, account)
            points = self._history(c, account) if history else []
        orders: list[Any] = rows["orders"]
        fills: list[FillRecord] = rows["fills"]
        books: list[StrategyBook] = rows["books"]
        decisions: list[DecisionRecord] = rows["decisions"]
        pauses: PauseState = rows["pauses"]
        state, reasons = self._pause(pauses)
        saved = rows["tracker"]
        tracker = (
            EquityTracker(saved)
            if isinstance(saved, TrackerState) and saved.equity_confirmed
            else None
        )
        today = trading_day_start(datetime.now(UTC))
        overview = Overview(
            environment=self.environment,
            account_id=account,
            pause_state=state,
            pause_reasons=reasons,
            equity=tracker.equity if tracker else None,
            measured_at=tracker.state.latest.at if tracker else None,
            today_pnl=tracker.daily_pnl
            if tracker
            and tracker.day_start == today
            and trading_day_start(tracker.state.latest.at) == today
            else None,
            drawdown=tracker.drawdown_ratio if tracker else None,
            limits=(),
            last_closed_bar=None,
            last_fill=max((f.event.exec_time for f in fills), default=None),
            key_expires_in_days=None,
            ai_mode=self.ai_mode,
        )
        return Snapshot(
            overview=overview,
            equity=points,
            positions=[self._position(b) for b in books if b.qty != 0],
            orders=[self._order(o) for o in orders],
            fills=[self._fill(f) for f in fills],
            logs=sorted(
                self._pause_logs(pauses) + rows["commands"], key=lambda e: e.at, reverse=True
            ),
            decisions=[self._decision(d) for d in decisions],
        )

    def _rows(self, c: sqlite3.Connection, account: str) -> dict[str, Any]:
        def newest(table: str) -> list[Any]:
            return [
                decode(payload)
                for (payload,) in c.execute(
                    f"SELECT payload FROM {table} WHERE account_id=? "  # noqa: S608 fixed names
                    "ORDER BY updated_at DESC, rowid DESC LIMIT ?",
                    (account, ROWS),
                )
            ]

        # Unresolved orders (active=1) are never cut off by the row limit: an old UNKNOWN
        # must keep its warning however many settled orders follow it.
        orders = [
            decode(payload)
            for (payload,) in c.execute(
                "SELECT payload FROM orders WHERE account_id=? AND (active=1 OR rowid IN ("
                "SELECT rowid FROM orders WHERE account_id=? AND active=0 "
                "ORDER BY updated_at DESC, rowid DESC LIMIT ?)) "
                "ORDER BY updated_at DESC, rowid DESC",
                (account, account, ROWS),
            )
        ]

        saved = c.execute(
            "SELECT payload FROM risk_states WHERE account_id=? AND key='equity_tracker'",
            (account,),
        ).fetchone()
        pause_row = c.execute(
            "SELECT payload FROM risk_states WHERE account_id=? AND key='pauses'", (account,)
        ).fetchone()
        commands = [
            self._command(source, state, payload, created)
            for source, state, payload, created in c.execute(
                "SELECT source, state, payload, created_at FROM commands WHERE account_id=? "
                "ORDER BY created_at DESC LIMIT ?",
                (account, ROWS),
            )
        ]
        return {
            "tracker": decode(saved[0]) if saved else None,
            "orders": orders,
            "fills": newest("fills"),
            "decisions": newest("decisions"),
            "books": [
                decode(p)
                for (p,) in c.execute(
                    "SELECT payload FROM books WHERE account_id=? ORDER BY key", (account,)
                )
            ],
            "pauses": PauseState.from_json(json.loads(pause_row[0])) if pause_row else PauseState(),
            "commands": commands,
        }

    @staticmethod
    def _history(c: sqlite3.Connection, account: str) -> list[EquityPoint]:
        # Only completed account stages. During replay the actual observation can be
        # much later than the boundary. No old risk peaks can be inferred from these.
        rows = c.execute(
            "SELECT i.payload FROM boundary_inputs i WHERE i.account_id=? "
            "AND i.key GLOB 'boundary_input:*:account' AND EXISTS ("
            "SELECT 1 FROM boundary_checkpoints p WHERE p.account_id=i.account_id "
            "AND p.key='boundary_checkpoint:' || substr(i.key,16) AND p.payload='true') "
            "ORDER BY i.key DESC LIMIT 721",
            (account,),
        )
        values: dict[datetime, Decimal] = {}
        for (payload,) in rows:
            snapshot, _ = decode(payload)
            if isinstance(snapshot, AccountSnapshot):
                values.setdefault(snapshot.at, snapshot.equity)
        return [EquityPoint(t, values[t], None) for t in sorted(values)]

    @staticmethod
    def _pause(pauses: PauseState) -> tuple[str, tuple[str, ...]]:
        active = pauses.active()
        account_wide = [p for p in active if p.strategy is None and p.symbol is None]
        state = "ACTIVE"
        for kind, label in SEVERITY:
            if any(p.kind is kind for p in account_wide):
                state = label
                break
        return state, tuple(p.reason for p in active)

    @staticmethod
    def _pause_logs(pauses: PauseState) -> list[LogEntry]:
        return [
            LogEntry(p.since, "pause", "system", f"{p.kind.value}: {p.reason}")
            for p in pauses.active()
        ]

    @staticmethod
    def _command(source: str, state: str, payload: str, created_ms: int) -> LogEntry:
        try:
            record = json.loads(payload)
            name = str(record.get("command") or record.get("name") or "command")
        except (ValueError, AttributeError):
            name = "command"
        at = EPOCH + timedelta(milliseconds=created_ms)
        return LogEntry(at, "command", source, f"{name} ({state})")

    @staticmethod
    def _position(book: StrategyBook) -> Position:
        return Position(
            strategy=book.strategy.value,
            symbol=book.symbol.value,
            side=_side(book.qty),
            quantity=abs(book.qty),
            entry_price=book.avg_price,
            mark_price=None,
            stop_price=book.stop_price.value if book.stop_price else None,
            exchange_stop_quantity=sum((s.qty for s in book.stops), Decimal(0)),
        )

    @staticmethod
    def _order(o: Any) -> Order:
        price = o.limit_price or o.trigger_price
        return Order(
            order_link_id=o.order_link_id or o.exchange_order_id,
            strategy=o.strategy.value,
            symbol=o.symbol.value,
            purpose=PURPOSES.get(o.purpose.value, o.purpose.value),
            side=_side(o.qty.value),
            quantity=abs(o.qty.value),
            price=price.value if price else None,
            status=o.state.value,
            filled=o.exchange_cum_exec_qty,
            created_at=o.created_at,
        )

    @staticmethod
    def _fill(f: FillRecord) -> Fill:
        e = f.event
        return Fill(
            exec_id=e.exec_id,
            order_link_id=e.order_link_id or e.exchange_order_id,
            symbol=e.symbol.value,
            side=_side(e.qty.value),
            price=e.price.value,
            quantity=abs(e.qty.value),
            fee=e.fee,
            at=e.exec_time,
        )

    @staticmethod
    def _decision(d: DecisionRecord) -> Decision:
        rejected = ", ".join(r.code.value for r in d.rejections)
        return Decision(
            signal_id=d.signal_id,
            at=d.decided_at,
            strategy=d.strategy.value,
            symbol=d.symbol.value,
            ai_score=None,
            reason=f"{d.kind.value}" + (f": {rejected}" if rejected else ""),
            cost_usd=None,
        )
