"""End-to-end tests for the cold-room archive API behaviour."""

from __future__ import annotations

import os
import sqlite3
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.main import app  # noqa: E402

BASE = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)


def iso(hour_offset: int) -> str:
    return (BASE + timedelta(hours=hour_offset)).isoformat().replace("+00:00", "Z")


def statuses(*segments, fill: str = "N") -> list[str]:
    """Build 60 statuses from (char, count) segments, padded with ``fill``."""
    out: list[str] = []
    for char, count in segments:
        out.extend([char] * count)
    assert len(out) <= 60, out
    out.extend([fill] * (60 - len(out)))
    return out


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_path = tmp_path / "archive.sqlite3"
    monkeypatch.setenv("COLDROOM_DB_PATH", str(db_path))
    with TestClient(app) as test_client:
        yield test_client


def post_hour(client, offset: int, minute_states: list[str]):
    return client.post(
        "/archive/hours",
        json={
            "cold_room": "room-a",
            "hour_start": iso(offset),
            "statuses": minute_states,
        },
    )


def query(client, start_off: int, end_off: int, min_run: int, room="room-a"):
    return client.get(
        "/query",
        params={
            "cold_room": room,
            "start": iso(start_off),
            "end": iso(end_off),
            "min_run": min_run,
        },
    )


# ------------------------------------------------------------------ archiving
def test_hour_requires_60_ordered_statuses(client):
    r = post_hour(client, 0, ["T"] * 59)
    assert r.status_code == 422
    r = client.post(
        "/archive/hours",
        json={
            "cold_room": "room-a",
            "hour_start": iso(0),
            "statuses": ["T"] * 59 + ["X"],
        },
    )
    assert r.status_code == 422


def test_hour_start_must_be_whole_hour(client):
    r = client.post(
        "/archive/hours",
        json={
            "cold_room": "room-a",
            "hour_start": "2026-01-01T00:30:00Z",
            "statuses": ["N"] * 60,
        },
    )
    assert r.status_code == 422


def test_re_report_replaces_whole_hour(client):
    first = post_hour(client, 0, statuses(("T", 10)))
    assert first.status_code == 201 and first.json()["revision"] == 1
    second = post_hour(client, 0, statuses(("N", 60)))
    body = second.json()
    assert second.status_code == 201
    assert body["replaced"] is True and body["revision"] == 2

    r = query(client, 0, 1, 5)
    assert r.status_code == 200
    body = r.json()
    assert body["over_minutes"] == 0
    assert body["qualifying_runs"] == 0
    assert body["missing_minutes"] == 0


def test_correction_failure_keeps_old_archive(client):
    post_hour(client, 0, statuses(("T", 10)))
    # A structurally invalid correction must not touch the archived hour.
    bad = post_hour(client, 0, statuses(("T", 10))[:-1])
    assert bad.status_code == 422
    r = query(client, 0, 1, 5)
    assert r.json()["qualifying_runs"] == 1
    assert r.json()["over_minutes"] == 10


def test_correction_success_then_requery_uses_new_archive(client):
    post_hour(client, 0, statuses(("T", 10)))
    post_hour(client, 0, statuses(("T", 5)))
    r = query(client, 0, 1, 5)
    assert r.json()["qualifying_runs"] == 1
    r = query(client, 0, 1, 6)
    assert r.json()["qualifying_runs"] == 0
    assert r.json()["over_minutes"] == 5


# ---------------------------------------------------------------- window rules
def test_start_inclusive_end_exclusive(client):
    post_hour(client, 0, statuses(("T", 1)))
    post_hour(client, 1, statuses(("T", 1)))
    r = query(client, 0, 1, 1)
    assert r.json()["over_minutes"] == 1
    r = query(client, 1, 2, 1)
    assert r.json()["over_minutes"] == 1
    r = query(client, 2, 3, 1)
    assert r.json()["over_minutes"] == 0
    assert r.json()["missing_minutes"] == 60


def test_runs_join_across_hours(client):
    post_hour(client, 0, statuses(("N", 30), ("T", 30)))
    post_hour(client, 1, statuses(("T", 20), ("N", 40)))
    r = query(client, 0, 2, 1)
    body = r.json()
    assert body["total_runs"] == 1
    assert body["longest_run"] == 50
    assert body["qualifying_runs"] == 1


def test_missing_and_unreported_hours_break_runs(client):
    post_hour(client, 0, statuses(("T", 10), ("M", 5), ("T", 10), ("N", 35)))
    # hour 1 never reported -> 60 missing minutes, breaks runs
    post_hour(client, 2, statuses(("T", 10), ("N", 50)))
    r = query(client, 0, 3, 1)
    body = r.json()
    assert body["total_runs"] == 3
    # 5 explicit M minutes in hour 0 + all 60 minutes of the unreported hour 1
    assert body["missing_minutes"] == 65
    assert body["over_minutes"] == 30
    assert body["longest_run"] == 10


def test_truncation_happens_before_threshold(client):
    post_hour(client, 0, statuses(("T", 30), ("N", 30)))
    post_hour(client, 1, statuses(("T", 30), ("N", 30)))
    # Both hours run T for 30 minutes then N, so there are two 30-minute runs.
    r = query(client, 0, 2, 31)
    assert r.json()["qualifying_runs"] == 0
    assert r.json()["total_runs"] == 2
    r = query(client, 0, 2, 30)
    assert r.json()["qualifying_runs"] == 2


def test_window_start_truncates_leading_run(client):
    post_hour(client, 0, statuses(("T", 40), ("N", 20)))
    post_hour(client, 1, statuses(("T", 60)))
    # window [1h,2h) only sees hour 1: exactly 60 T minutes
    r = query(client, 1, 2, 60)
    body = r.json()
    assert body["qualifying_runs"] == 1
    assert body["over_minutes"] == 60


def test_window_end_excludes_last_hour(client):
    post_hour(client, 0, statuses(("T", 60)))
    post_hour(client, 1, statuses(("N", 60)))
    r = query(client, 0, 1, 60)
    assert r.json()["qualifying_runs"] == 1
    r = query(client, 0, 2, 60)
    body = r.json()
    assert body["qualifying_runs"] == 1
    # the N hour adds no over minutes and splits nothing into new run
    assert body["over_minutes"] == 60


def test_empty_archive_reports_all_missing(client):
    r = query(client, 0, 4, 1)
    body = r.json()
    assert body["qualifying_runs"] == 0
    assert body["total_runs"] == 0
    assert body["missing_minutes"] == 240


def test_other_room_is_isolated(client):
    post_hour(client, 0, statuses(("T", 10)))
    r = query(client, 0, 1, 1, room="room-b")
    assert r.json()["over_minutes"] == 0
    assert r.json()["missing_minutes"] == 60


# ------------------------------------------------------------------ validation
def test_query_rejects_bad_windows(client):
    assert query(client, 1, 1, 1).status_code == 422
    assert query(client, 2, 1, 1).status_code == 422
    r = client.get(
        "/query",
        params={"cold_room": "room-a", "start": "2026-01-01T00:15:00Z",
                "end": iso(1), "min_run": 1},
    )
    assert r.status_code == 422
    assert query(client, 0, 1, 0).status_code == 422


def test_epoch_minute_inputs_are_accepted(client):
    start = int(BASE.timestamp()) // 60
    r = client.get(
        "/query",
        params={"cold_room": "room-a", "start": start, "end": start + 60,
                "min_run": 1},
    )
    assert r.status_code == 200


# ----------------------------------------------------------------- consistency
def test_query_sees_one_committed_state_during_correction(client):
    """A reader racing a correction must never see a half-applied hour."""
    post_hour(client, 0, statuses(("T", 60)))
    stop = threading.Event()
    errors: list[str] = []

    def reader():
        while not stop.is_set():
            r = query(client, 0, 1, 1)
            if r.status_code != 200:
                errors.append(f"status {r.status_code}")
                continue
            body = r.json()
            # Either the old hour (60 T) or the corrected hour (60 N) - never
            # a mixture such as 20 T, which would mean a torn write.
            if body["over_minutes"] not in (60, 0):
                errors.append(f"torn read: over_minutes={body['over_minutes']}")

    thread = threading.Thread(target=reader)
    thread.start()
    try:
        for _ in range(20):
            post_hour(client, 0, statuses(("N", 60)))
            post_hour(client, 0, statuses(("T", 60)))
            time.sleep(0.01)
    finally:
        stop.set()
        thread.join(timeout=5)
    assert not errors, errors[:3]
