"""Pure archive-query logic for a single cold room.

All times are handled as *absolute minute indices* (unix epoch minutes, UTC), so
there are no timezone/DST gaps: every hour is exactly 60 minutes long.

Definitions used by the query endpoint (``start`` and ``end`` are absolute hour
boundaries):
  * the window is the half-open minute interval ``[start, end)``; a minute at
    ``start`` counts, a minute at ``end`` does not;
  * missing-report minutes (``M``) always break an over-temperature run and are
    counted separately; an hour that was never reported is entirely missing;
  * a run is a maximal consecutive sequence of ``T`` minutes inside the window
    after truncating to ``[start, end)``, i.e. a run may join two adjacent hours;
  * only runs with at least ``min_run`` over-temperature minutes count towards
    ``qualifying_runs``; ``total_runs`` counts every non-empty run.

The whole window is evaluated from one committed snapshot (taken inside
``read_snapshot``).
"""

from __future__ import annotations

from dataclasses import dataclass

from .db import HOUR_MINUTES, STATUS_CODES

MINUTE_PER_HOUR = HOUR_MINUTES


@dataclass(frozen=True)
class WindowResult:
    qualifying_runs: int
    total_runs: int
    missing_minutes: int
    over_minutes: int
    longest_run: int


def hour_start_of(minute: int) -> int:
    """Absolute minute index of the hour boundary containing ``minute``."""
    return (minute // MINUTE_PER_HOUR) * MINUTE_PER_HOUR


def normalize_statuses(raw: list[str]) -> str:
    """Validate a submitted hour and return the 60-char canonical string."""
    if len(raw) != HOUR_MINUTES:
        raise ValueError(f"expected {HOUR_MINUTES} minute statuses, got {len(raw)}")
    invalid = [s for s in raw if s not in STATUS_CODES]
    if invalid:
        raise ValueError(f"invalid status values: {invalid[:5]}")
    return "".join(raw)


def evaluate_window(
    archive,
    cold_room: str,
    start: int,
    end: int,
    min_run: int,
) -> WindowResult:
    """Evaluate one archived window in a single committed snapshot."""
    if start % MINUTE_PER_HOUR != 0 or end % MINUTE_PER_HOUR != 0:
        raise ValueError("window boundaries must be full hours")
    if end <= start:
        raise ValueError("end must be after start")
    if min_run < 1:
        raise ValueError("min_run must be >= 1")

    first_hour = start
    last_hour = end - MINUTE_PER_HOUR
    with archive.read_snapshot() as conn:
        rows = conn.execute(
            "SELECT hour_start, statuses FROM hour_archive "
            "WHERE cold_room=? AND hour_start BETWEEN ? AND ? "
            "ORDER BY hour_start",
            (cold_room, first_hour, last_hour),
        ).fetchall()

    by_hour = {row["hour_start"]: row["statuses"] for row in rows}

    # Build the truncated window as one contiguous status string.  An hour that
    # was never reported contributes 60 minutes of "M" (missing report), which
    # both breaks runs and adds to the missing-minute count.
    minutes: list[str] = []
    for boundary in range(start, end, MINUTE_PER_HOUR):
        statuses = by_hour.get(boundary)
        if statuses is None:
            minutes.extend("M" * MINUTE_PER_HOUR)
        else:
            minutes.append(statuses)

    flat = "".join(minutes)

    missing_minutes = flat.count("M")
    over_minutes = flat.count("T")

    runs: list[int] = []
    current = 0
    for char in flat:
        if char == "T":
            current += 1
        else:  # "N" or "M" both terminate a run
            if current:
                runs.append(current)
                current = 0
    if current:
        runs.append(current)

    longest = max(runs) if runs else 0
    qualifying = sum(1 for run in runs if run >= min_run)
    return WindowResult(
        qualifying_runs=qualifying,
        total_runs=len(runs),
        missing_minutes=missing_minutes,
        over_minutes=over_minutes,
        longest_run=longest,
    )
