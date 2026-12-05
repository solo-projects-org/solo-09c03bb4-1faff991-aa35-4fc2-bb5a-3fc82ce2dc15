# API requests

Assumes the service is running at `http://localhost:8000`
(`docker compose up --build`). Times are UTC whole hours; epoch **minutes** are
also accepted by `/query` (e.g. `start=29453760` for 2026-01-01T00:00Z).

## 1. Archive hours

Hour 00:00 — 25 normal minutes, then 35 over-temperature minutes.

```bash
curl -sS -X POST http://localhost:8000/archive/hours \
  -H 'Content-Type: application/json' \
  -d '{
    "cold_room": "room-a",
    "hour_start": "2026-01-01T00:00:00Z",
    "statuses": [
      "N","N","N","N","N","N","N","N","N","N",
      "N","N","N","N","N","N","N","N","N","N",
      "N","N","N","N","N",
      "T","T","T","T","T","T","T","T","T","T",
      "T","T","T","T","T","T","T","T","T","T",
      "T","T","T","T","T","T","T","T","T","T",
      "T","T","T","T","T"
    ]
  }'
```

Hour 01:00 — 20 over-temperature minutes, 5 missing reports, then 35 normal.

```bash
curl -sS -X POST http://localhost:8000/archive/hours \
  -H 'Content-Type: application/json' \
  -d '{
    "cold_room": "room-a",
    "hour_start": "2026-01-01T01:00:00Z",
    "statuses": [
      "T","T","T","T","T","T","T","T","T","T",
      "T","T","T","T","T","T","T","T","T","T",
      "M","M","M","M","M",
      "N","N","N","N","N","N","N","N","N","N",
      "N","N","N","N","N","N","N","N","N","N",
      "N","N","N","N","N","N","N","N","N","N",
      "N","N","N","N","N"
    ]
  }'
```

Hour 02:00 is **not reported** — the service treats it as 60 missing minutes.

Hour 03:00 — 10 over-temperature minutes, then normal.

```bash
curl -sS -X POST http://localhost:8000/archive/hours \
  -H 'Content-Type: application/json' \
  -d '{
    "cold_room": "room-a",
    "hour_start": "2026-01-01T03:00:00Z",
    "statuses": [
      "T","T","T","T","T","T","T","T","T","T",
      "N","N","N","N","N","N","N","N","N","N",
      "N","N","N","N","N","N","N","N","N","N",
      "N","N","N","N","N","N","N","N","N","N",
      "N","N","N","N","N","N","N","N","N","N",
      "N","N","N","N","N","N","N","N","N","N"
    ]
  }'
```

## 2. Query the window

Window `[2026-01-01T00:00Z, 2026-01-01T04:00Z)`, minimum run 30 minutes.
Hour 00's 35 T minutes join hour 01's 20 T minutes into a 55-minute run; the
5 missing minutes break it; the unreported hour 02 is all missing; hour 03
contributes a 10-minute run that does not qualify.

```bash
curl -sS 'http://localhost:8000/query?cold_room=room-a&start=2026-01-01T00:00:00Z&end=2026-01-01T04:00:00Z&min_run=30'
```

Expected:

```json
{
  "cold_room": "room-a",
  "window": {
    "start": "2026-01-01T00:00:00Z",
    "end": "2026-01-01T04:00:00Z",
    "minutes": 240
  },
  "min_run": 30,
  "qualifying_runs": 1,
  "total_runs": 2,
  "over_minutes": 65,
  "missing_minutes": 65,
  "longest_run": 55
}
```

## 3. Correct hour 01:00 (full-hour replacement)

```bash
curl -sS -X POST http://localhost:8000/archive/hours \
  -H 'Content-Type: application/json' \
  -d '{
    "cold_room": "room-a",
    "hour_start": "2026-01-01T01:00:00Z",
    "statuses": [
      "N","N","N","N","N","N","N","N","N","N",
      "N","N","N","N","N","N","N","N","N","N",
      "N","N","N","N","N","N","N","N","N","N",
      "N","N","N","N","N","N","N","N","N","N",
      "N","N","N","N","N","N","N","N","N","N",
      "N","N","N","N","N","N","N","N","N","N"
    ]
  }'
```

Response marks `"replaced": true` and `"revision": 2`.

## 4. Re-query after the correction

```bash
curl -sS 'http://localhost:8000/query?cold_room=room-a&start=2026-01-01T00:00:00Z&end=2026-01-01T04:00:00Z&min_run=30'
```

Expected: the old 55-minute run is gone; hour 00 now ends a 35-minute run at
the hour boundary, and hour 03 keeps its 10-minute run. Missing minutes drop
to the unreported hour only.

```json
{
  "cold_room": "room-a",
  "window": {
    "start": "2026-01-01T00:00:00Z",
    "end": "2026-01-01T04:00:00Z",
    "minutes": 240
  },
  "min_run": 30,
  "qualifying_runs": 1,
  "total_runs": 2,
  "over_minutes": 45,
  "missing_minutes": 60,
  "longest_run": 35
}
```

## 5. Inspect one archived hour

```bash
curl -sS 'http://localhost:8000/archive/hours?cold_room=room-a&hour_start=2026-01-01T01:00:00Z'
```

## Failure paths (old archive stays in effect)

- Fewer/more than 60 statuses, or an unknown status letter → HTTP 422; the
  previously committed hour is untouched.
- Query with a non-whole-hour or reversed window → HTTP 422.

## 6. Backlog review (`/review/backlog`)

Reconstructs the missing-report backlog a quality inspector would have seen
during a past period.  Two half-open ranges are supplied:

- `due_start` / `due_end`: the whole-hour range that *should have been
  reported*, inclusive start, exclusive end (UTC whole hours or epoch minutes);
- `review_start` / `review_end`: the elapsed UTC interval the review covers,
  inclusive start, exclusive end (UTC whole seconds; epoch seconds or ISO-8601).

Rules: a due hour only counts after it ends; an hour never archived at that
instant is 60 missing minutes, otherwise its `M` count applies.  Commits are
bookkept by UTC second, and when several commits land in the same second the
state **after the last commit** wins.  Catching an hour up lowers the backlog;
a later degraded re-report raises it again; a failed re-report never reaches
the ledger.

The response gives the peak backlog, the first second it was reached, and
`missing_minute_seconds` = the sum over every segment of
`backlog minutes × segment duration in seconds`.

### Catch-up then re-missing, step by step

Let the review window be `[T0, T0+60)` and let the previous whole hour already
be due but unreported (60 missing minutes at the window start).

```bash
# at about T0+10s: catch the overdue hour up completely -> backlog 60 -> 0
curl -sS -X POST http://localhost:8000/archive/hours \
  -H 'Content-Type: application/json' \
  -d '{
    "cold_room": "room-a",
    "hour_start": "2026-01-01T00:00:00Z",
    "statuses": ["N","N","N","N","N","N","N","N","N","N",
                 "N","N","N","N","N","N","N","N","N","N",
                 "N","N","N","N","N","N","N","N","N","N",
                 "N","N","N","N","N","N","N","N","N","N",
                 "N","N","N","N","N","N","N","N","N","N",
                 "N","N","N","N","N","N","N","N","N","N"]
  }'

# at about T0+30s: re-report the same hour with 5 missing minutes -> 0 -> 5
curl -sS -X POST http://localhost:8000/archive/hours \
  -H 'Content-Type: application/json' \
  -d '{
    "cold_room": "room-a",
    "hour_start": "2026-01-01T00:00:00Z",
    "statuses": ["M","M","M","M","M",
                 "N","N","N","N","N","N","N","N","N","N",
                 "N","N","N","N","N","N","N","N","N","N",
                 "N","N","N","N","N","N","N","N","N","N",
                 "N","N","N","N","N","N","N","N","N","N",
                 "N","N","N","N","N","N","N","N","N","N",
                 "N","N","N","N","N","N","N","N","N","N"]
  }'
```

After the window elapses (epoch seconds shown for clarity; ISO-8601 instants
work too):

```bash
curl -sS 'http://localhost:8000/review/backlog?cold_room=room-a'\
'&due_start=2026-01-01T00:00:00Z&due_end=2026-01-01T02:00:00Z'\
'&review_start=<T0>&review_end=<T0+60>'
```

With commits exactly at `T0+10` and `T0+30` the levels are
`60` for 10 s, `0` for 20 s, `5` for 30 s, so:

```json
{
  "cold_room": "room-a",
  "due_hours": {
    "start": "2026-01-01T00:00:00Z",
    "end": "2026-01-01T02:00:00Z",
    "minutes": 120
  },
  "review_window": { "start": "<T0 iso>", "end": "<T0+60 iso>", "minutes": 60 },
  "history_start": "<enablement iso>",
  "no_history_intervals": [],
  "peak_minutes": 60,
  "peak_at": "<T0 iso>",
  "missing_minute_seconds": 750
}
```

`750 = 60×10 + 0×20 + 5×30`.  A fully runnable version that records the real
commit seconds (so scheduling jitter cannot skew the arithmetic) and asserts
the result is `examples/backlog_demo.sh`:

```bash
BASE=http://localhost:8000 bash examples/backlog_demo.sh
```

### No-history intervals on an older database

Review bookkeeping starts the first time backlog review is enabled for a
database; hours already archived then become the baseline and the marker
survives restarts.  Any part of a review window before that second is returned
in `no_history_intervals`, excluded from the totals, with `peak_at` set to
`null` when the whole window predates history:

```json
{
  "history_start": "2026-01-01T00:00:00Z",
  "no_history_intervals": [
    { "start": "2025-12-31T23:00:00Z", "end": "2026-01-01T00:00:00Z" }
  ],
  "peak_minutes": 0,
  "peak_at": null,
  "missing_minute_seconds": 0
}
```

### Review failure paths

- Reversed or non-whole-hour due range, a reversed review range, a non-whole-
  second instant, or a due range over `COLDROOM_MAX_WINDOW_HOURS` → HTTP 422.
- A review reads one committed snapshot; hours re-reported while it runs either
  are visible throughout or not at all.

