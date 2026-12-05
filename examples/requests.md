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
