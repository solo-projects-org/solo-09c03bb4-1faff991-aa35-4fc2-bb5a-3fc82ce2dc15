"""FastAPI application: archive API for one cold room."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from pydantic import BaseModel, Field, field_validator

from . import archive_logic, backlog_logic, timeutil
from .db import DEFAULT_DB_PATH, Archive

MINUTE_PER_HOUR = archive_logic.MINUTE_PER_HOUR
MAX_WINDOW_HOURS = int(os.environ.get("COLDROOM_MAX_WINDOW_HOURS", "744"))

Status = Literal["N", "T", "M"]


# ---------------------------------------------------------------- API schemas
class HourReport(BaseModel):
    """One hour of minute states, submitted in order."""

    cold_room: Annotated[str, Field(min_length=1, max_length=64)]
    hour_start: datetime
    statuses: Annotated[list[Status], Field(min_length=60, max_length=60)]

    @field_validator("cold_room")
    @classmethod
    def _no_blank_room(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("cold_room must not be blank")
        return value

    @field_validator("hour_start")
    @classmethod
    def _whole_hour_utc(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        value = value.astimezone(timezone.utc)
        if value.minute or value.second or value.microsecond:
            raise ValueError("hour_start must be an exact whole hour")
        return value


class HourReportAck(BaseModel):
    cold_room: str
    hour_start: str
    statuses_received: int
    replaced: bool
    revision: int
    updated_at: str


class Window(BaseModel):
    start: str
    end: str
    minutes: int


class QueryResult(BaseModel):
    cold_room: str
    window: Window
    min_run: int
    qualifying_runs: int
    total_runs: int
    over_minutes: int
    missing_minutes: int
    longest_run: int


class ArchivedHour(BaseModel):
    cold_room: str
    hour_start: str
    reported_minutes: int
    missing_minutes: int
    over_minutes: int
    revision: int
    updated_at: str


class NoHistoryInterval(BaseModel):
    start: str
    end: str


class BacklogReview(BaseModel):
    cold_room: str
    due_hours: Window
    review_window: Window
    history_start: str
    no_history_intervals: list[NoHistoryInterval]
    peak_minutes: int
    peak_at: str | None
    missing_minute_seconds: int


# -------------------------------------------------------------------- helpers
def to_minute(dt: datetime) -> int:
    """Absolute minute index (UTC) of a datetime; caller has already normalised."""
    return int(dt.timestamp()) // 60


def minute_to_iso(minute: int) -> str:
    return (
        datetime.fromtimestamp(minute * 60, tz=timezone.utc)
        .isoformat()
        .replace("+00:00", "Z")
    )


def parse_window_param(raw: str, name: str) -> int:
    """Accept an ISO-8601 whole hour (``...T00:00:00Z``) or an epoch minute."""
    text = raw.strip()
    try:
        minute = int(text)
    except ValueError:
        pass
    else:
        if minute % MINUTE_PER_HOUR != 0:
            raise HTTPException(
                status_code=422, detail=f"{name} must be a whole hour boundary"
            )
        return minute

    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise HTTPException(
            status_code=422, detail=f"{name} is not a valid ISO-8601 time"
        ) from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt = dt.astimezone(timezone.utc)
    if dt.minute or dt.second or dt.microsecond:
        raise HTTPException(
            status_code=422, detail=f"{name} must be an exact whole hour"
        )
    return to_minute(dt)


def parse_second_param(raw: str, name: str) -> int:
    """Accept an ISO-8601 UTC instant (whole second) or an epoch second."""
    text = raw.strip()
    try:
        return int(text)
    except ValueError:
        pass

    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise HTTPException(
            status_code=422, detail=f"{name} is not a valid ISO-8601 time"
        ) from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt = dt.astimezone(timezone.utc)
    if dt.microsecond:
        raise HTTPException(
            status_code=422, detail=f"{name} must be a whole second"
        )
    return int(dt.timestamp())


def second_to_iso(second: int) -> str:
    return (
        datetime.fromtimestamp(second, tz=timezone.utc)
        .isoformat()
        .replace("+00:00", "Z")
    )


def get_archive(request: Request) -> Archive:
    return request.app.state.archive


# ------------------------------------------------------------------------ app
@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.archive = Archive(os.environ.get("COLDROOM_DB_PATH", DEFAULT_DB_PATH))
    yield


app = FastAPI(
    title="Cold room archive API",
    version="1.1.0",
    description="Archive, query and review minute-level monitoring history for one cold room.",
    lifespan=lifespan,
)


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/archive/hours", response_model=HourReportAck, status_code=201)
def submit_hour(
    report: HourReport,
    archive: Archive = Depends(get_archive),
) -> HourReportAck:
    """Archive one hour; a re-report atomically replaces the whole hour."""
    hour_start = to_minute(report.hour_start)
    try:
        statuses = archive_logic.normalize_statuses(report.statuses)
    except ValueError as exc:  # defensive; Pydantic already rejects bad shapes
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    commit_second = timeutil.utc_now_second()
    with archive.write_transaction() as conn:
        existing = conn.execute(
            "SELECT revision FROM hour_archive WHERE cold_room=? AND hour_start=?",
            (report.cold_room, hour_start),
        ).fetchone()
        replaced = existing is not None
        revision = (existing["revision"] + 1) if replaced else 1
        # A re-report replaces the whole hour in the same transaction.  If the
        # transaction does not commit, the old row remains in force and no
        # ledger entry is written either, so a failed re-report cannot move the
        # backlog.
        conn.execute(
            "INSERT OR REPLACE INTO hour_archive "
            "(cold_room, hour_start, statuses, revision, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (report.cold_room, hour_start, statuses, revision, now),
        )
        # Ledger bookkeeping commits together with the hour archive; several
        # commits in one wall-clock second keep insertion order, and review
        # folds them as last-commit-wins.
        archive.append_ledger(
            conn,
            cold_room=report.cold_room,
            hour_start=hour_start,
            commit_second=commit_second,
            missing_minutes=statuses.count("M"),
            revision=revision,
        )
        revision_row = conn.execute(
            "SELECT revision FROM hour_archive WHERE cold_room=? AND hour_start=?",
            (report.cold_room, hour_start),
        ).fetchone()
        revision = revision_row["revision"]

    return HourReportAck(
        cold_room=report.cold_room,
        hour_start=minute_to_iso(hour_start),
        statuses_received=len(report.statuses),
        replaced=replaced,
        revision=revision,
        updated_at=now,
    )


@app.get("/archive/hours", response_model=ArchivedHour)
def read_hour(
    cold_room: str = Query(..., min_length=1, max_length=64),
    hour_start: str = Query(..., description="ISO-8601 whole hour or epoch minute"),
    archive: Archive = Depends(get_archive),
) -> ArchivedHour:
    """Inspect what is currently archived for one hour."""
    minute = parse_window_param(hour_start, "hour_start")
    row = archive.get_hour(cold_room, minute)
    if row is None:
        raise HTTPException(status_code=404, detail="hour not archived")
    statuses = row["statuses"]
    return ArchivedHour(
        cold_room=cold_room,
        hour_start=minute_to_iso(row["hour_start"]),
        reported_minutes=len(statuses),
        missing_minutes=statuses.count("M"),
        over_minutes=statuses.count("T"),
        revision=row["revision"],
        updated_at=row["updated_at"],
    )


@app.get("/query", response_model=QueryResult)
def query_window(
    cold_room: str = Query(..., min_length=1, max_length=64),
    start: str = Query(..., description="window start, inclusive (whole hour)"),
    end: str = Query(..., description="window end, exclusive (whole hour)"),
    min_run: int = Query(
        ...,
        ge=1,
        description="minimum over-temperature minutes for a run to qualify",
        alias="min_run",
    ),
    archive: Archive = Depends(get_archive),
) -> QueryResult:
    start_minute = parse_window_param(start, "start")
    end_minute = parse_window_param(end, "end")
    if end_minute <= start_minute:
        raise HTTPException(status_code=422, detail="end must be after start")
    if (end_minute - start_minute) // MINUTE_PER_HOUR > MAX_WINDOW_HOURS:
        raise HTTPException(
            status_code=422,
            detail=f"window exceeds {MAX_WINDOW_HOURS} hours",
        )

    try:
        result = archive_logic.evaluate_window(
            archive, cold_room, start_minute, end_minute, min_run
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return QueryResult(
        cold_room=cold_room,
        window=Window(
            start=minute_to_iso(start_minute),
            end=minute_to_iso(end_minute),
            minutes=end_minute - start_minute,
        ),
        min_run=min_run,
        qualifying_runs=result.qualifying_runs,
        total_runs=result.total_runs,
        over_minutes=result.over_minutes,
        missing_minutes=result.missing_minutes,
        longest_run=result.longest_run,
    )


@app.get("/review/backlog", response_model=BacklogReview)
def review_backlog(
    cold_room: str = Query(..., min_length=1, max_length=64),
    due_start: str = Query(
        ..., description="first due hour, inclusive (whole hour, UTC)"
    ),
    due_end: str = Query(
        ..., description="one past the last due hour, exclusive (whole hour, UTC)"
    ),
    review_start: str = Query(
        ..., description="review window start, inclusive (UTC whole second)"
    ),
    review_end: str = Query(
        ..., description="review window end, exclusive (UTC whole second)"
    ),
    archive: Archive = Depends(get_archive),
) -> BacklogReview:
    """Reconstruct the missing-report backlog over a past period.

    Due hours count only after they end; an unreported hour is 60 missing
    minutes and an archived hour is missing as many minutes as it carries ``M``.
    Ledger commits are replayed by UTC second, last commit of a second wins, so
    catching an hour up lowers the backlog and a later degraded re-report can
    raise it again.  One review always reads a single committed snapshot; the
    window before review was first enabled is returned as no-history.
    """
    due_start_minute = parse_window_param(due_start, "due_start")
    due_end_minute = parse_window_param(due_end, "due_end")
    if due_end_minute <= due_start_minute:
        raise HTTPException(status_code=422, detail="due_end must be after due_start")
    if (due_end_minute - due_start_minute) // MINUTE_PER_HOUR > MAX_WINDOW_HOURS:
        raise HTTPException(
            status_code=422,
            detail=f"due-hour range exceeds {MAX_WINDOW_HOURS} hours",
        )

    start_second = parse_second_param(review_start, "review_start")
    end_second = parse_second_param(review_end, "review_end")
    if end_second <= start_second:
        raise HTTPException(
            status_code=422, detail="review_end must be after review_start"
        )

    try:
        result = backlog_logic.evaluate_backlog(
            archive,
            cold_room,
            due_start_minute,
            due_end_minute,
            start_second,
            end_second,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return BacklogReview(
        cold_room=cold_room,
        due_hours=Window(
            start=minute_to_iso(result.due_hours[0]),
            end=minute_to_iso(result.due_hours[1]),
            minutes=result.due_hours[1] - result.due_hours[0],
        ),
        review_window=Window(
            start=second_to_iso(result.review_window[0]),
            end=second_to_iso(result.review_window[1]),
            minutes=result.review_window[1] - result.review_window[0],
        ),
        history_start=second_to_iso(result.history_start),
        no_history_intervals=[
            NoHistoryInterval(
                start=second_to_iso(interval.start),
                end=second_to_iso(interval.end),
            )
            for interval in result.no_history_intervals
        ],
        peak_minutes=result.peak_minutes,
        peak_at=second_to_iso(result.peak_at) if result.peak_at is not None else None,
        missing_minute_seconds=result.missing_minute_seconds,
    )
