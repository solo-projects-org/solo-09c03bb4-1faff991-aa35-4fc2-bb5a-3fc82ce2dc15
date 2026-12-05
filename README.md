# Cold-room archive API

An archive service for **one cold room**. It stores the minute-level states
reported hour by hour and answers two inspector questions: *inside a window,
how many qualifying consecutive over-temperature runs are there, and how many
minutes are missing?* and *during an elapsed review period, how did the
missing-report backlog evolve — its peak, when it was first reached, and the
total missing-minute-time accumulated?*

## Semantics

- Statuses per minute: `N` (normal), `T` (over-temperature), `M` (missing report).
- One hour = 60 statuses, all in chronological order. A re-report **replaces the
  whole hour** atomically; a failed correction rolls back and the old archive
  stays in effect.
- Window `[start, end)`: `start` is inclusive, `end` is exclusive, both must be
  whole-hour boundaries. Only minutes inside the window are considered.
- An over-temperature run is a maximal consecutive sequence of `T` minutes. It
  is built after truncating to the window, and **may span adjacent hours**
  (e.g. the tail of hour A plus the head of hour B can form one run).
- Missing minutes (`M`) **break a run**. An hour that was never reported counts
  as 60 missing minutes.
- `qualifying_runs`: runs with at least `min_run` over-temperature minutes.
  `total_runs`: all non-empty runs in the window.
- A query reads its entire window from **one committed snapshot**, so a
  concurrent correction is either fully visible or not at all.

### Backlog review semantics (`/review/backlog`)

- Inputs are two half-open ranges: the due whole-hour range `[due_start,
  due_end)` and the elapsed UTC review interval `[review_start, review_end)`
  in whole seconds.
- A due hour contributes only **after the hour ends**. An hour with no archived
  state at an instant is 60 missing minutes; an archived hour is missing as
  many minutes as it carries `M` statuses.
- Bookkeeping is in UTC epoch **seconds**. Each committed hour submission
  appends a ledger row in the same transaction as the archive row; several
  commits in one second keep submission order and review folds them as **last
  committed state wins**. A failed re-report rolls back together with its
  ledger row, so it never moves the backlog.
- Catching an overdue hour up shrinks the backlog; a later re-report that
  brings `M` minutes back grows it again.
- The response reports `peak_minutes`, `peak_at` (first second the peak was
  reached) and `missing_minute_seconds`, the sum over all segments of
  `backlog minutes × segment duration seconds`.
- Ledger history starts the first time review is enabled for a database;
  already-archived hours become the baseline at that second and the marker is
  stored in the database, so a restart never resets it. The part of a review
  window before that second is returned as `no_history_intervals` and excluded
  from the totals.
- Re-reports may continue while a review runs; one review always evaluates a
  single committed snapshot.

## Run with Docker Compose

```bash
docker compose up --build
# API on http://localhost:8000, docs on /docs
```

Archive data persists in the `coldroom-data` volume. Set `COLDROOM_PORT` to
change the host port.

## API

| Method | Path            | Purpose                                        |
| ------ | --------------- | ---------------------------------------------- |
| POST   | `/archive/hours`| Submit / re-report one hour (60 statuses)      |
| GET    | `/archive/hours`| Inspect the currently archived hour            |
| GET    | `/query`        | Count qualifying runs + missing minutes        |
| GET    | `/review/backlog` | Reconstruct missing-report backlog over time |
| GET    | `/healthz`      | Health check                                   |

Times are UTC ISO-8601 whole hours (`2026-01-01T00:00:00Z`) or epoch **minutes**
for hour boundaries; review instants accept UTC ISO-8601 whole seconds or epoch
**seconds**. Whole-minute/second storage means there are no timezone/DST holes.

See `examples/requests.md` for copy-paste curl requests: archiving hours,
re-querying after a correction, and reviewing the backlog. The runnable
catch-up-then-re-missing demo is `examples/backlog_demo.sh`.

## Tests

```bash
pip install -r requirements.txt httpx pytest
python -m pytest -q
```

## Notes / limitations

- A window is capped at `COLDROOM_MAX_WINDOW_HOURS` (default 744) hours; the
  same cap applies to the review due-hour range.
- Only whole hours can be reported, matching the "60 minute states per hour"
  reporting protocol; partial hours are not modelled.
- Deletion of archived hours is not exposed (append/correct only).
- The ledger is append-only and retains one row per committed submission (plus
  one baseline row per pre-existing hour when review is first enabled); there
  is no retention/cleanup job yet.
- Review history cannot be reconstructed before the enablement second on a
  database that already existed; those intervals are explicitly reported as
  no-history rather than guessed.
