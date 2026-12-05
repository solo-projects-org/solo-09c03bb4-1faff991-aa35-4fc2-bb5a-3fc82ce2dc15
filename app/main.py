"""FastAPI application: archive API for one cold room."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from pydantic import BaseModel, Field, field_validator

from . import archive_logic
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


def get_archive(request: Request) -> Archive:
    return request.app.state.archive


# ------------------------------------------------------------------------ app
@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.archive = Archive(os.environ.get("COLDROOM_DB_PATH", DEFAULT_DB_PATH))
    yield


app = FastAPI(
    title="Cold room archive API",
    version="1.0.0",
    description="Archive and query minute-level over-temperature history for one cold room.",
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
    with archive.write_transaction() as conn:
        existing = conn.execute(
            "SELECT revision FROM hour_archive WHERE cold_room=? AND hour_start=?",
            (report.cold_room, hour_start),
        ).fetchone()
        replaced = existing is not None
        # A re-report replaces the whole hour in the same transaction.  If the
        # transaction does not commit, the old row remains in force.
        conn.execute(
            "INSERT OR REPLACE INTO hour_archive "
            "(cold_room, hour_start, statuses, revision, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                report.cold_room,
                hour_start,
                statuses,
                (existing["revision"] + 1) if replaced else 1,
                now,
            ),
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
