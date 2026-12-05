# Cold-room archive API

An archive service for **one cold room**. It stores the minute-level states
reported hour by hour and answers the inspector's question: *inside a window,
how many qualifying consecutive over-temperature runs are there, and how many
minutes are missing?*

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
| GET    | `/healthz`      | Health check                                   |

Times are UTC ISO-8601 whole hours (`2026-01-01T00:00:00Z`) or epoch **minutes**.
Whole minutes: all storage uses absolute minute indices, so there are no
timezone/DST holes.

See `examples/requests.md` for copy-paste curl requests: archiving hours and
re-querying after a correction.

## Tests

```bash
pip install -r requirements.txt httpx pytest
python -m pytest -q
```

## Notes / limitations

- A window is capped at `COLDROOM_MAX_WINDOW_HOURS` (default 744) hours.
- Only whole hours can be reported, matching the "60 minute states per hour"
  reporting protocol; partial hours are not modelled.
- Deletion of archived hours is not exposed (append/correct only).
