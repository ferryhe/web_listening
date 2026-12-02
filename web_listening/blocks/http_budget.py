"""Persistent HTTP allowance shared by governed operations."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

EXHAUSTED = "http_budget.exhausted"
RequestKind = Literal["robots", "page", "download", "content"]


class HttpBudgetError(RuntimeError):
    """The HTTP allowance could not be used safely."""

    http_budget_operation_id: str | None = None
    http_budget_usage: HttpBudgetOperation | None = None


class HttpBudgetLimitConflict(HttpBudgetError):
    def __init__(self) -> None:
        super().__init__("HTTP allowance ID already has a different limit")


class HttpBudgetExhausted(HttpBudgetError):
    """No allowance is available for the next HTTP send."""

    def __init__(self, usage: HttpBudgetOperation) -> None:
        super().__init__("shared HTTP allowance exhausted")
        self.usage = usage
        self.redirect_hops = ()


class HttpBudgetSpec(BaseModel):
    """Consumer-selected allowance identity and fixed maximum."""

    model_config = ConfigDict(extra="forbid")

    budget_id: Annotated[str, Field(min_length=1, max_length=200)]
    limit: Annotated[int, Field(strict=True, ge=0, le=2**63 - 1)]

    def open(self) -> HttpBudget:
        return HttpBudget(default_http_budget_path(), self.budget_id, self.limit)


def default_http_budget_path(db_path: str | Path | None = None) -> Path:
    if db_path is None:
        from web_listening.config import settings

        db_path = settings.db_path
    database = Path(db_path)
    return database.with_name(database.name + ".http-budget.sqlite")


class HttpBudgetEvent(BaseModel):
    ordinal: int
    kind: RequestKind
    url: str
    redirect_hop: int
    attempt: int
    status: Literal["reserved", "attempted", "blocked", "cache_hit", "not_sent"]


class HttpBudgetReceipt(BaseModel):
    schema_version: Literal["http-budget-receipt.v1"] = "http-budget-receipt.v1"
    budget_id: str
    limit: int
    used_before: int
    used_this_operation: int
    attempted_this_operation: int
    unconfirmed_this_operation: int
    total_used: int
    remaining: int
    operation_id: str
    operation: str
    scope_key: str | None
    scope_id: int | None
    run_id: int | str | None
    started_at: str
    stop_reason: str | None
    events: list[HttpBudgetEvent]


_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS http_allowances (
        budget_id TEXT PRIMARY KEY,
        request_limit INTEGER NOT NULL,
        used INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS http_operations (
        operation_id TEXT PRIMARY KEY,
        budget_id TEXT NOT NULL REFERENCES http_allowances,
        operation TEXT NOT NULL,
        scope_key TEXT,
        scope_id INTEGER,
        run_id INTEGER,
        used_before INTEGER NOT NULL,
        started_at TEXT NOT NULL,
        stop_reason TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS http_events (
        ordinal INTEGER PRIMARY KEY,
        operation_id TEXT NOT NULL REFERENCES http_operations,
        kind TEXT NOT NULL,
        url TEXT NOT NULL,
        redirect_hop INTEGER NOT NULL,
        attempt INTEGER NOT NULL,
        status TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS http_operations_budget ON http_operations(budget_id)",
    "CREATE INDEX IF NOT EXISTS http_events_operation ON http_events(operation_id)",
)

_active_operation: ContextVar[HttpBudgetOperation | None] = ContextVar(
    "http_budget_operation", default=None
)
_request_context: ContextVar[_HttpRequestContext | None] = ContextVar(
    "http_budget_request_context", default=None
)
_direct_stop: ContextVar[str | None] = ContextVar("http_budget_direct_stop", default=None)


@contextmanager
def _connect(path: Path, *, write: bool = False) -> Iterator[sqlite3.Connection]:
    try:
        with closing(sqlite3.connect(path, timeout=30)) as connection, connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield connection
    except (sqlite3.Error, OSError) as error:
        raise HttpBudgetError("unable to access the HTTP allowance ledger") from error


class HttpBudget:
    """A fixed allocation. Reopening an ID never restores spent units."""

    def __init__(self, path: str | Path, budget_id: str, limit: int) -> None:
        spec = HttpBudgetSpec(budget_id=budget_id, limit=limit)
        self.path = Path(path).resolve()
        self.budget_id = spec.budget_id
        self.limit = spec.limit

    def check_existing_limit(self) -> None:
        """Validate an existing allocation without opening an operation or creating an allowance."""
        if not self.path.exists():
            return
        with _connect(self.path) as connection:
            table = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'http_allowances'"
            ).fetchone()
            if table is None:
                return
            allowance = connection.execute(
                "SELECT request_limit FROM http_allowances WHERE budget_id = ?", (self.budget_id,),
            ).fetchone()
            if allowance is not None and allowance["request_limit"] != self.limit:
                raise HttpBudgetLimitConflict()

    def begin(
        self,
        operation: str,
        *,
        scope_key: str | None = None,
        scope_id: int | None = None,
        run_id: int | str | None = None,
    ) -> HttpBudgetOperation:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            raise HttpBudgetError("unable to open the HTTP allowance ledger directory") from error
        operation_id = uuid4().hex
        with _connect(self.path, write=True) as connection:
            for statement in _SCHEMA:
                connection.execute(statement)
            connection.execute(
                "INSERT OR IGNORE INTO http_allowances(budget_id, request_limit) VALUES (?, ?)",
                (self.budget_id, self.limit),
            )
            allowance = connection.execute(
                "SELECT request_limit, used FROM http_allowances WHERE budget_id = ?",
                (self.budget_id,),
            ).fetchone()
            if allowance["request_limit"] != self.limit:
                raise HttpBudgetLimitConflict()
            connection.execute(
                """
                INSERT INTO http_operations
                (operation_id, budget_id, operation, scope_key, scope_id, run_id, used_before, started_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    operation_id, self.budget_id, operation, scope_key, scope_id,
                    run_id, allowance["used"], datetime.now(UTC).isoformat(),
                ),
            )
        return HttpBudgetOperation(self.path, self.budget_id, operation_id)

    @contextmanager
    def operation(
        self,
        operation: str,
        *,
        scope_key: str | None = None,
        scope_id: int | None = None,
        run_id: int | str | None = None,
    ) -> Iterator[HttpBudgetOperation]:
        with self.begin(operation, scope_key=scope_key, scope_id=scope_id, run_id=run_id).activate(
            finish=True
        ) as usage:
            yield usage


@dataclass(frozen=True, slots=True)
class HttpBudgetOperation:
    path: Path
    budget_id: str
    operation_id: str

    @contextmanager
    def activate(self, *, finish: bool = False) -> Iterator[HttpBudgetOperation]:
        active = _active_operation.get()
        if active is not None and active != self:
            raise HttpBudgetError("another HTTP allowance operation is already active")
        token = _active_operation.set(self)
        stop_token = _direct_stop.set(None)
        try:
            yield self
        except BaseException as error:
            if isinstance(error, HttpBudgetError) and error.http_budget_operation_id == self.operation_id:
                # This operation's own finish or receipt already failed.
                raise
            from web_listening.blocks.governed_read import (
                GOVERNED_READ_RUNTIME_ERRORS,
                governed_read_failure_details,
            )

            BaseException.__setattr__(error, "http_budget_operation_id", self.operation_id)
            reason = getattr(getattr(error, "envelope", None), "reason_code", None)
            if isinstance(error, GOVERNED_READ_RUNTIME_ERRORS):
                error.http_budget_usage = self
                reason, _ = governed_read_failure_details(error)
            try:
                self.finish(reason or ("operation_failed" if isinstance(error, Exception) else "cancelled"))
            except HttpBudgetError:
                error.add_note("HTTP allowance stop-reason persistence failed")
            raise
        else:
            if finish:
                self.finish(_direct_stop.get() or "completed")
        finally:
            _direct_stop.reset(stop_token)
            _active_operation.reset(token)

    def bind(
        self,
        *,
        scope_key: str | None = None,
        scope_id: int | None = None,
        run_id: int | str | None = None,
    ) -> None:
        with _connect(self.path, write=True) as connection:
            connection.execute(
                """
                UPDATE http_operations SET
                    scope_key = coalesce(?, scope_key),
                    scope_id = coalesce(?, scope_id),
                    run_id = coalesce(?, run_id)
                WHERE operation_id = ?
                """,
                (scope_key, scope_id, run_id, self.operation_id),
            )

    def finish(self, reason: str, *, overwrite: bool = False) -> None:
        try:
            with _connect(self.path, write=True) as connection:
                connection.execute(
                    """
                    UPDATE http_operations SET stop_reason = ?
                    WHERE operation_id = ? AND (stop_reason IS NULL OR ?)
                    """,
                    (reason, self.operation_id, overwrite),
                )
        except HttpBudgetError as error:
            error.http_budget_operation_id = self.operation_id
            error.http_budget_usage = self
            raise

    def record_delivery_failure(
        self, error: BaseException, stage: str, *,
        scope_key: str | None = None,
        scope_id: int | None = None, run_id: int | None = None,
    ) -> None:
        BaseException.__setattr__(error, "http_budget_operation_id", self.operation_id)
        try:
            if scope_key is not None or scope_id is not None or run_id is not None:
                self.bind(scope_key=scope_key, scope_id=scope_id, run_id=run_id)
            self.finish(stage, overwrite=True)
        except HttpBudgetError:
            error.add_note("HTTP allowance delivery-stage persistence failed")

    def receipt(self) -> dict:
        try:
            receipts = read_http_budget(self.path, self.budget_id, operation_id=self.operation_id)
            if not receipts:
                raise HttpBudgetError("HTTP allowance operation was not found")
        except HttpBudgetError as error:
            error.http_budget_operation_id = self.operation_id
            raise
        return receipts[0]

    def _record(
        self, kind: RequestKind, url: str, redirect_hop: int, attempt: int, status: str
    ) -> int:
        with _connect(self.path, write=True) as connection:
            if status == "reserved":
                debited = connection.execute(
                    """
                    UPDATE http_allowances SET used = used + 1
                    WHERE budget_id = ? AND used < request_limit
                    """,
                    (self.budget_id,),
                ).rowcount
                if not debited:
                    status = "blocked"
            if status == "check":
                available = connection.execute(
                    "SELECT used < request_limit FROM http_allowances WHERE budget_id = ?",
                    (self.budget_id,),
                ).fetchone()[0]
                if available:
                    return 0
                status = "blocked"
            event = connection.execute(
                """
                INSERT INTO http_events(operation_id, kind, url, redirect_hop, attempt, status)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (self.operation_id, kind, url, redirect_hop, attempt, status),
            ).lastrowid
            if status == "blocked":
                connection.execute(
                    "UPDATE http_operations SET stop_reason = ? WHERE operation_id = ?",
                    (EXHAUSTED, self.operation_id),
                )
        if status == "blocked":
            raise HttpBudgetExhausted(self)
        return event

@dataclass(slots=True)
class HttpSendReservation:
    usage: HttpBudgetOperation
    ordinal: int
    attempted: bool = False
    settled: bool = False

    @contextmanager
    def send(self, before_send: Callable[[], None] | None = None) -> Iterator[None]:
        try:
            if before_send is not None:
                before_send()
            self.attempted = True
            yield
        except BaseException as error:
            self.finish(error)
            raise
        else:
            self.finish()

    def finish(self, primary_error: BaseException | None = None) -> None:
        if self.settled:
            return
        # A killed process leaves a charged, unconfirmed reservation.
        status = "attempted" if self.attempted else "not_sent"
        try:
            with _connect(self.usage.path, write=True) as connection:
                changed = connection.execute(
                    "UPDATE http_events SET status = ? WHERE ordinal = ? AND status = 'reserved'",
                    (status, self.ordinal),
                ).rowcount
                if changed and not self.attempted:
                    connection.execute(
                        "UPDATE http_allowances SET used = used - 1 WHERE budget_id = ?",
                        (self.usage.budget_id,),
                    )
        except HttpBudgetError:
            if primary_error is None:
                raise
            primary_error.add_note("HTTP send reservation could not be finalized")
        else:
            self.settled = True


@contextmanager
def http_budget_delivery_stage(usage: HttpBudgetOperation | None, stage: str) -> Iterator[None]:
    try:
        yield
    except BaseException as exc:
        if usage is not None:
            usage.record_delivery_failure(exc, stage)
        raise


def read_http_budget(
    path: str | Path, budget_id: str, *, operation_id: str | None = None
) -> list[dict]:
    """Read existing operation receipts without issuing a new allowance."""
    path = Path(path)
    if not path.is_file():
        return []
    with _connect(path) as connection:
        operations = connection.execute(
            """
            SELECT o.*, a.request_limit AS "limit", a.used AS total_used
            FROM http_operations o JOIN http_allowances a USING (budget_id)
            WHERE o.budget_id = ? AND (? IS NULL OR o.operation_id = ?)
            ORDER BY o.rowid
            """,
            (budget_id, operation_id, operation_id),
        ).fetchall()
        receipts = []
        for operation in operations:
            data = dict(operation)
            data["events"] = [
                dict(event) for event in connection.execute(
                    """
                    SELECT ordinal, kind, url, redirect_hop, attempt, status FROM http_events
                    WHERE operation_id = ? ORDER BY ordinal
                    """,
                    (operation["operation_id"],),
                )
            ]
            attempted = sum(event["status"] == "attempted" for event in data["events"])
            unconfirmed = sum(event["status"] == "reserved" for event in data["events"])
            data.update(
                used_this_operation=attempted + unconfirmed,
                attempted_this_operation=attempted,
                unconfirmed_this_operation=unconfirmed,
                remaining=data["limit"] - data["total_used"],
            )
            receipts.append(HttpBudgetReceipt.model_validate(data).model_dump(mode="json"))
    return receipts


@dataclass(slots=True)
class _HttpRequestContext:
    kind: RequestKind
    attempt: int
    kind_for_url: Callable[[str], RequestKind] | None
    kind_for_response: Callable[[int, str], RequestKind | None] | None
    event_ids: list[int] = field(default_factory=list)


@contextmanager
def http_request_context(
    kind: RequestKind,
    *,
    attempt: int = 1,
    kind_for_url: Callable[[str], RequestKind] | None = None,
    kind_for_response: Callable[[int, str], RequestKind | None] | None = None,
) -> Iterator[None]:
    """Label this read and retry ordinal without changing gateway authority."""
    token = _request_context.set(_HttpRequestContext(kind, attempt, kind_for_url, kind_for_response))
    try:
        yield
    finally:
        _request_context.reset(token)


def note_http_response(status: int, headers: Mapping[str, str]) -> None:
    usage, request = current_http_budget(), _request_context.get()
    if usage is None or request is None or request.kind_for_response is None or not request.event_ids:
        return
    content_type = next((value for name, value in headers.items() if name.casefold() == "content-type"), "")
    media_type = content_type.split(";", 1)[0].strip().casefold()
    kind = request.kind_for_response(status, media_type)
    if kind is None:
        return
    with _connect(usage.path, write=True) as connection:
        connection.executemany(
            """UPDATE http_events SET kind = ?
               WHERE ordinal = ? AND operation_id = ? AND status = 'attempted' AND kind != 'robots'""",
            ((kind, ordinal, usage.operation_id) for ordinal in request.event_ids),
        )


def current_http_budget() -> HttpBudgetOperation | None:
    return _active_operation.get()


def begin_http_budget(
    spec: HttpBudgetSpec | None,
    operation: str,
    *,
    scope_key: str | None = None,
    scope_id: int | None = None,
    run_id: int | None = None,
) -> HttpBudgetOperation | None:
    if spec is not None:
        if current_http_budget() is not None:
            raise HttpBudgetError("an HTTP allowance operation is already active")
        return spec.open().begin(operation, scope_key=scope_key, scope_id=scope_id, run_id=run_id)
    return None


def _request_labels(url: str, robots: bool) -> tuple[RequestKind, int]:
    request = _request_context.get()
    attempt = request.attempt if request is not None else 1
    if robots:
        return "robots", attempt
    if request is None:
        return "page", attempt
    kind = request.kind_for_url(url) if request.kind_for_url is not None else request.kind
    return kind, attempt


def check_http_budget(url: str, redirect_hop: int, *, robots: bool = False) -> None:
    if usage := current_http_budget():
        kind, attempt = _request_labels(url, robots)
        usage._record(kind, url, redirect_hop, attempt, "check")


def record_http_cache_hit(url: str, redirect_hop: int = 0, *, robots: bool = False) -> None:
    if usage := current_http_budget():
        kind, attempt = _request_labels(url, robots)
        usage._record(kind, url, redirect_hop, attempt, "cache_hit")


def note_direct_access_stop(reason: str | None) -> None:
    if current_http_budget() is not None:
        _direct_stop.set(reason)


def reserve_http_send(
    url: str, redirect_hop: int, *, robots: bool = False,
) -> HttpSendReservation | None:
    if usage := current_http_budget():
        kind, attempt = _request_labels(url, robots)
        ordinal = usage._record(kind, url, redirect_hop, attempt, "reserved")
        request = _request_context.get()
        if not robots and request is not None and request.kind_for_response is not None:
            request.event_ids.append(ordinal)
        return HttpSendReservation(usage, ordinal)
    return None


@contextmanager
def http_send(
    url: str, redirect_hop: int, *,
    robots: bool = False, before_send: Callable[[], None] | None = None,
) -> Iterator[None]:
    reservation = reserve_http_send(url, redirect_hop, robots=robots)
    if reservation is None:
        yield
    else:
        with reservation.send(before_send):
            yield
