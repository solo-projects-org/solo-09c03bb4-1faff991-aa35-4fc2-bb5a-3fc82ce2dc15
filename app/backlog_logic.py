"""Pure backlog-review logic for one cold room.

The inspector asks: after late reports catch up, how many monitoring minutes
were still unfindable during a past period, and for how long did each backlog
level persist?  Two time domains appear:

  * *hour boundaries* in absolute UTC minutes (the reporting protocol's hours);
  * *commit instants* in UTC epoch seconds (when an hour entered the archive).

Definitions (both caller-supplied ranges are half-open ``[start, end)``):

  * a due hour contributes to the backlog only once the hour has fully ended,
    i.e. starting at its end boundary;
  * an hour with no archived state at an instant is missing all 60 minutes;
    an archived hour is missing as many minutes as it carries ``M`` statuses;
  * bookkeeping follows UTC epoch seconds: a commit changes the backlog at its
    commit second, and when several commits share a second the state *after the
    last commit of that second* is what counts;
  * filling an hour in shrinks the backlog; a later re-report that brings ``M``
    minutes back grows it again.  Failed re-reports never commit, so they never
    reach the ledger and never move the backlog;
  * an older database only has ledger history from the second backlog review
    was first enabled (the archived hours existing at that moment are taken as
    the baseline).  The part of a review window before that second is returned
    as a no-history interval and excluded from every total; a restart does not
    reset the marker because it lives in the database.

A review evaluates one committed snapshot: all ledger rows it reads come from
the same ``read_snapshot`` transaction.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .db import HOUR_MINUTES

MINUTE_PER_HOUR = HOUR_MINUTES


@dataclass(frozen=True)
class NoHistoryInterval:
    """A half-open ``[start, end)`` UTC epoch-second interval without history."""

    start: int
    end: int


@dataclass(frozen=True)
class BacklogResult:
    cold_room: str
    due_hours: tuple[int, int]  # [start, end) hour boundaries, minute indices
    review_window: tuple[int, int]  # [start, end) UTC epoch seconds
    history_start: int  # UTC epoch second from which archive history exists
    no_history_intervals: tuple[NoHistoryInterval, ...]
    peak_minutes: int  # highest backlog (missing minutes) reached in-window
    peak_at: int | None  # UTC epoch second when the peak was first reached
    missing_minute_seconds: int  # sum of backlog minutes * segment duration seconds


@dataclass
class _HourHistory:
    """Ledger entries for one hour, folded to one state per commit second."""

    entries: list[tuple[int, int]] = field(default_factory=list)  # (second, missing)

    def state_at(self, second: int) -> int | None:
        """Missing minutes of the last commit at or before ``second``."""
        current = None
        for commit_second, missing in self.entries:
            if commit_second <= second:
                current = missing
            else:
                break
        return current


def _collapse_ledger(rows) -> dict[int, _HourHistory]:
    """Fold raw ledger rows into per-hour histories with last-commit-per-second wins."""
    histories: dict[int, _HourHistory] = {}
    for row in rows:
        history = histories.setdefault(row["hour_start"], _HourHistory())
        commit_second = row["commit_second"]
        missing = row["missing_minutes"]
        if history.entries and history.entries[-1][0] == commit_second:
            # Same wall-clock second: the final commit of that second wins.
            history.entries[-1] = (commit_second, missing)
        else:
            history.entries.append((commit_second, missing))
    return histories


def evaluate_backlog(
    archive,
    cold_room: str,
    due_start: int,
    due_end: int,
    review_start: int,
    review_end: int,
) -> BacklogResult:
    """Reconstruct the backlog curve over one half-open review window.

    ``due_start``/``due_end`` are whole-hour boundaries in absolute minute
    indices; ``review_start``/``review_end`` are UTC epoch seconds.  Both ranges
    are inclusive-start, exclusive-end.
    """
    if due_start % MINUTE_PER_HOUR != 0 or due_end % MINUTE_PER_HOUR != 0:
        raise ValueError("due-hour boundaries must be full hours")
    if due_end <= due_start:
        raise ValueError("due end must be after due start")
    if review_end <= review_start:
        raise ValueError("review end must be after review start")

    history_start = archive.review_enabled_at()

    # The portion of the review window before history exists cannot be
    # reconstructed; accounting starts at the enablement baseline.
    no_history: tuple[NoHistoryInterval, ...] = ()
    if review_start < history_start < review_end:
        no_history = (NoHistoryInterval(review_start, history_start),)
    elif history_start >= review_end:
        no_history = (NoHistoryInterval(review_start, review_end),)

    eff_start = max(review_start, history_start)
    eff_end = review_end
    if eff_start >= eff_end:
        return BacklogResult(
            cold_room=cold_room,
            due_hours=(due_start, due_end),
            review_window=(review_start, review_end),
            history_start=history_start,
            no_history_intervals=no_history,
            peak_minutes=0,
            peak_at=None,
            missing_minute_seconds=0,
        )

    # Everything the review may touch comes from one committed snapshot.
    with archive.read_snapshot() as conn:
        rows = archive.ledger_rows(conn, cold_room, review_end)
    histories = _collapse_ledger(rows)

    due_hours = range(due_start, due_end, MINUTE_PER_HOUR)

    # Initial state at the effective window's left edge.  An hour counts only
    # once it is due (its end boundary is at or before eff_start); its starting
    # level is the last committed state at or before that instant, or 60 if
    # nothing was ever archived for it.
    backlog = 0
    current_missing: dict[int, int] = {}
    due_seen: set[int] = set()
    for hour_start in due_hours:
        due_second = (hour_start + MINUTE_PER_HOUR) * 60
        if due_second <= eff_start:
            due_seen.add(hour_start)
            history = histories.get(hour_start)
            missing = (
                history.state_at(eff_start)
                if history is not None
                else MINUTE_PER_HOUR
            )
            if missing is None:
                missing = MINUTE_PER_HOUR
            current_missing[hour_start] = missing
            backlog += missing

    # Event seconds strictly inside the effective window: hour end boundaries
    # and folded ledger commits.  Commits landing exactly at review_end are
    # excluded (the ledger query already filters commit_second < review_end).
    event_seconds: set[int] = set()
    for hour_start in due_hours:
        due_second = (hour_start + MINUTE_PER_HOUR) * 60
        if eff_start < due_second < eff_end:
            event_seconds.add(due_second)
    for hour_start, history in histories.items():
        if not (due_start <= hour_start < due_end):
            continue
        for commit_second, _ in history.entries:
            if eff_start < commit_second < eff_end:
                event_seconds.add(commit_second)

    peak = backlog
    peak_at = eff_start
    total = 0
    cursor = eff_start

    for second in sorted(event_seconds):
        # The level just before `second` held over [cursor, second).
        total += backlog * (second - cursor)

        # Boundary events first: an hour becomes due at its end boundary.  An
        # early submission (commit before the boundary) is already remembered in
        # current_missing and becomes the starting level; otherwise the hour
        # starts as 60 missing.
        for hour_start in due_hours:
            due_second = (hour_start + MINUTE_PER_HOUR) * 60
            if due_second == second and hour_start not in due_seen:
                due_seen.add(hour_start)
                level = current_missing.get(hour_start, MINUTE_PER_HOUR)
                current_missing[hour_start] = level
                backlog += level

        # Commit events: for hours already due, swap the old missing level for
        # the newly committed one.  Early submissions are only remembered.
        for hour_start, history in histories.items():
            if not (due_start <= hour_start < due_end):
                continue
            for commit_second, missing in history.entries:
                if commit_second != second:
                    continue
                if hour_start in due_seen:
                    backlog += missing - current_missing[hour_start]
                current_missing[hour_start] = missing

        cursor = second
        if backlog > peak:
            peak = backlog
            peak_at = second

    # Tail segment [cursor, eff_end) at the final level.
    total += backlog * (eff_end - cursor)
    if backlog > peak:
        peak = backlog
        peak_at = cursor

    return BacklogResult(
        cold_room=cold_room,
        due_hours=(due_start, due_end),
        review_window=(review_start, review_end),
        history_start=history_start,
        no_history_intervals=no_history,
        peak_minutes=peak,
        peak_at=peak_at,
        missing_minute_seconds=total,
    )
