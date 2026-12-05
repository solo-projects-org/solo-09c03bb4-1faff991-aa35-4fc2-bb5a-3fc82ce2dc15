"""End-to-end tests for the backlog review API."""

from __future__ import annotations

import os
import sqlite3
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import timeutil  # noqa: E402
from app.main import app  # noqa: E402

# Fixed epoch base: 2026-01-01T00:00:00Z.  Due hours end at base+3600*k.
BASE_SECOND = 1767225600
ROOM = "room-a"


def iso_second(second: int) -> str:
    import datetime as _dt

    return (
        _dt.datetime.fromtimestamp(second, tz=_dt.timezone.utc)
        .isoformat()
        .replace("+00:00", "Z")
    )


def iso_hour(second: int) -> str:
    # Whole-hour instants are valid hour_start values too.
    return iso_second(second)


def statuses(*segments, fill: str = "N") -> list[str]:
    out: list[str] = []
    for char, count in segments:
        out.extend([char] * count)
    assert len(out) <= 60, out
    out.extend([fill] * (60 - len(out)))
    return out


class FakeClock:
    def __init__(self, value: int) -> None:
        self.value = value

    def __call__(self) -> int:
        return self.value

    def set(self, value: int) -> None:
        self.value = value


@pytest.fixture()
def clock(monkeypatch):
    fake = FakeClock(BASE_SECOND - 100)
    monkeypatch.setattr(timeutil, "utc_now_second", fake)
    return fake


@pytest.fixture()
def client(tmp_path, monkeypatch, clock):
    db_path = tmp_path / "archive.sqlite3"
    monkeypatch.setenv("COLDROOM_DB_PATH", str(db_path))
    with TestClient(app) as test_client:
        yield test_client, db_path


def post_hour(c, hour_second: int, minute_states: list[str], room: str = ROOM):
    return c.post(
        "/archive/hours",
        json={
            "cold_room": room,
            "hour_start": iso_hour(hour_second),
            "statuses": minute_states,
        },
    )

def review(c, due_start, due_end, rev_start, rev_end, room: str = ROOM):
    return c.get(
        "/review/backlog",
        params={
            "cold_room": room,
            "due_start": iso_hour(due_start),
            "due_end": iso_hour(due_end),
            "review_start": rev_start,  # epoch seconds accepted directly
            "review_end": rev_end,
        },
    )


H0 = BASE_SECOND
H1 = BASE_SECOND + 3600
H2 = BASE_SECOND + 7200
H3 = BASE_SECOND + 10800


# ------------------------------------------------------------- basic backlog
def test_unreported_hours_count_as_60_missing_after_due(client):
    c, _ = client
    # Nothing reported at all; review the three due hours over 3h after H0 end.
    r = review(c, H0, H3, H1, H3 + 3600)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["peak_minutes"] == 180
    assert body["peak_at"] == iso_second(H3)
    # Levels: 60 for 3600s, 120 for 3600s, 180 for 3600s.
    assert body["missing_minute_seconds"] == (60 + 120 + 180) * 3600
    assert body["no_history_intervals"] == []
    assert body["history_start"] == iso_second(BASE_SECOND - 100)


def test_archived_m_minutes_set_the_hour_level(client, clock):
    c, _ = client
    clock.set(H0 - 10)
    post_hour(c, H0, statuses(("M", 10)))
    r = review(c, H0, H3, H1, H3 + 3600)
    body = r.json()
    assert body["peak_minutes"] == 130  # 10 + 60 + 60 at the end
    # 10 for 3600s, 70 for 3600s, 130 for 3600s.
    assert body["missing_minute_seconds"] == (10 + 70 + 130) * 3600


def test_due_hour_not_counted_before_its_end(client):
    c, _ = client
    # Window starts before hour 0 ends: first boundary event is at H1.
    r = review(c, H0, H1, H0, H2)
    body = r.json()
    assert body["peak_minutes"] == 60
    assert body["peak_at"] == iso_second(H1)
    # Backlog is 0 over [H0, H1), then 60 over [H1, H2).
    assert body["missing_minute_seconds"] == 60 * 3600


# ------------------------------------------------- catch-up then re-missing
def test_catching_up_shrinks_backlog(client, clock):
    c, _ = client
    clock.set(H1 + 100)  # hour 0 is late
    post_hour(c, H0, statuses(("N", 60)))  # fully filled
    r = review(c, H0, H2, H1, H3)
    body = r.json()
    # 60 missing over [H1, H1+100), then 0 until H2, then 60 for the unreported H1.
    assert body["peak_minutes"] == 60
    assert body["peak_at"] == iso_second(H1)
    assert body["missing_minute_seconds"] == 60 * 100 + 60 * 3600


def test_re_report_with_m_minutes_grows_backlog_again(client, clock):
    c, _ = client
    clock.set(H1 + 100)
    post_hour(c, H0, statuses(("N", 60)))
    clock.set(H1 + 400)
    post_hour(c, H0, statuses(("M", 5), ("N", 55)))
    r = review(c, H0, H2, H1, H2)
    body = r.json()
    # [H1, +100): 60; [+100, +400): 0; [+400, H2): 5
    assert body["missing_minute_seconds"] == 60 * 100 + 0 * 300 + 5 * (3600 - 400)
    assert body["peak_minutes"] == 60
    assert body["peak_at"] == iso_second(H1)


def test_same_second_uses_state_after_last_commit(client, clock):
    c, _ = client
    clock.set(H1 + 100)
    post_hour(c, H0, statuses(("N", 60)))       # commit 1 at +100
    post_hour(c, H0, statuses(("M", 3), ("N", 57)))  # commit 2, same second
    r = review(c, H0, H1, H1, H2)
    body = r.json()
    # The fully-filled commit never exists as an observed state: level is 60
    # until +100, then 3 for the rest of the window.
    assert body["missing_minute_seconds"] == 60 * 100 + 3 * (3600 - 100)


def test_failed_re_report_never_moves_backlog(client, clock):
    c, _ = client
    clock.set(H1 + 100)
    post_hour(c, H0, statuses(("N", 60)))
    bad = c.post(
        "/archive/hours",
        json={
            "cold_room": ROOM,
            "hour_start": iso_hour(H0),
            "statuses": ["N"] * 59,  # invalid shape -> 422, no ledger row
        },
    )
    assert bad.status_code == 422
    r = review(c, H0, H1, H1, H2)
    body = r.json()
    # Only the successful commit counts: 60 for 100s, then 0.
    assert body["missing_minute_seconds"] == 60 * 100
    assert body["peak_minutes"] == 60


def test_early_submission_becomes_starting_level_at_due_boundary(client, clock):
    c, _ = client
    clock.set(H0 - 50)  # reported before the hour even ends
    post_hour(c, H0, statuses(("M", 10)))
    r = review(c, H0, H2, H1, H2)
    body = r.json()
    # Hour 0 starts due already at level 10; hour 1 never reported -> +60 at H2
    # is outside the window, so only 10 holds over the whole window.
    assert body["missing_minute_seconds"] == 10 * 3600
    assert body["peak_minutes"] == 10
    assert body["peak_at"] == iso_second(H1)


# ------------------------------------------------------------- window edges
def test_review_window_is_half_open(client, clock):
    c, _ = client
    clock.set(H1)  # commit exactly at the review start
    post_hour(c, H0, statuses(("N", 60)))
    clock.set(H2)  # commit exactly at the review end
    post_hour(c, H1, statuses(("N", 60)))
    r = review(c, H0, H2, H1, H2)
    body = r.json()
    # Start-inclusive: H0 fill is visible from H1 (level 0). End-exclusive: the
    # H1 fill at H2 is not visible; unreported H1 holds 60 over nothing here
    # because it only becomes due at H2.  So level stays 0 throughout.
    assert body["missing_minute_seconds"] == 0
    assert body["peak_minutes"] == 0
    assert body["peak_at"] == iso_second(H1)

    # Widen the end by one second: H1 is still not due (due at H2), but the
    # tail second now belongs to the window.
    r2 = review(c, H0, H2, H1, H2 + 1)
    body2 = r2.json()
    # At H2 the boundary and the commit happen in the same second; boundary is
    # applied first then the commit, so the resulting level is 0.
    assert body2["missing_minute_seconds"] == 0


def test_commit_at_end_second_is_excluded(client, clock):
    c, _ = client
    # Hour 0 unreported; a fill lands exactly at the review end second.
    clock.set(H2)
    post_hour(c, H0, statuses(("N", 60)))
    r = review(c, H0, H1, H1, H2)
    body = r.json()
    # The fill at H2 is excluded: full 60-minute backlog over the whole window.
    assert body["missing_minute_seconds"] == 60 * 3600
    assert body["peak_minutes"] == 60


# ------------------------------------------------------------- no history
def test_window_before_history_is_marked_no_history(client, clock):
    c, _ = client
    enabled = BASE_SECOND - 100
    # Review an interval entirely before review was enabled... simulate an old
    # database by rebuilding the marker far in the future instead.
    with sqlite3.connect(os.environ["COLDROOM_DB_PATH"]) as conn:
        conn.execute("UPDATE review_state SET int_value=? WHERE key='enabled_at'",
                     (H3,))
        conn.execute("DELETE FROM archive_ledger")
    clock.set(H3 + 1200)
    post_hour(c, H0, statuses(("N", 60)))
    r = review(c, H0, H1, H1, H3 + 3600)
    assert r.status_code == 200
    body = r.json()
    # [H1, H3) has no history; accounting restarts at the H3 baseline with the
    # fill already committed at H3+1200: level 60 until +1200, then 0.
    assert body["no_history_intervals"] == [
        {"start": iso_second(H1), "end": iso_second(H3)}
    ]
    assert body["history_start"] == iso_second(H3)
    assert body["missing_minute_seconds"] == 60 * 1200
    assert body["peak_minutes"] == 60
    assert body["peak_at"] == iso_second(H3)


def test_window_entirely_before_history_returns_zero_totals(client):
    c, _ = client
    with sqlite3.connect(os.environ["COLDROOM_DB_PATH"]) as conn:
        conn.execute("UPDATE review_state SET int_value=? WHERE key='enabled_at'",
                     (H3,))
        conn.execute("DELETE FROM archive_ledger")
    r = review(c, H0, H2, H1, H2)
    body = r.json()
    assert body["no_history_intervals"] == [
        {"start": iso_second(H1), "end": iso_second(H2)}
    ]
    assert body["peak_minutes"] == 0
    assert body["peak_at"] is None
    assert body["missing_minute_seconds"] == 0


def test_old_database_gets_baseline_at_enablement(tmp_path, monkeypatch, clock):
    db_path = tmp_path / "legacy.sqlite3"
    # Build a legacy database with the old schema only (no ledger tables).
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE hour_archive (cold_room TEXT NOT NULL, hour_start INTEGER "
        "NOT NULL, statuses TEXT NOT NULL, revision INTEGER NOT NULL, updated_at "
        "TEXT NOT NULL, PRIMARY KEY (cold_room, hour_start))"
    )
    conn.execute(
        "INSERT INTO hour_archive VALUES (?, ?, ?, ?, ?)",
        (ROOM, H0 // 60, "M" * 5 + "N" * 55, 1, "legacy"),
    )
    conn.execute(
        "INSERT INTO hour_archive VALUES (?, ?, ?, ?, ?)",
        (ROOM, H1 // 60, "N" * 60, 1, "legacy"),
    )
    conn.commit()
    conn.close()

    clock.set(H3)  # review becomes enabled exactly at H3
    monkeypatch.setenv("COLDROOM_DB_PATH", str(db_path))
    with TestClient(app) as c:
        r = review(c, H0, H2, H1, H3 + 3600)
        body = r.json()
        # No history for [H1, H3); at H3 the baseline takes effect: hour 0 = 5
        # missing, hour 1 = 0, and both hours are already due -> backlog 5.
        assert body["no_history_intervals"] == [
            {"start": iso_second(H1), "end": iso_second(H3)}
        ]
        assert body["peak_minutes"] == 5
        assert body["peak_at"] == iso_second(H3)
        assert body["missing_minute_seconds"] == 5 * 3600


def test_restart_keeps_marker_and_baseline(tmp_path, monkeypatch, clock):
    db_path = tmp_path / "persist.sqlite3"
    monkeypatch.setenv("COLDROOM_DB_PATH", str(db_path))
    clock.set(H0 - 10)
    with TestClient(app) as c:
        post_hour(c, H0, statuses(("M", 7)))
    marker_before = clock.value  # enablement happened around BASE_SECOND-100
    # Reopen with a much later wall clock: the stored marker must survive.
    clock.set(H3 + 9999)
    with TestClient(app) as c:
        with sqlite3.connect(db_path) as raw:
            marker = raw.execute(
                "SELECT int_value FROM review_state WHERE key='enabled_at'"
            ).fetchone()[0]
            ledger_count = raw.execute(
                "SELECT COUNT(*) FROM archive_ledger"
            ).fetchone()[0]
        assert marker < H0
        assert marker_before >= marker
        assert ledger_count == 1  # no duplicate baseline on restart
        r = review(c, H0, H1, H1, H2)
        body = r.json()
        assert body["history_start"] == iso_second(marker)
        assert body["peak_minutes"] == 7


# ------------------------------------------------------------- multi-hour curve
def test_full_curve_across_two_due_hours(client, clock):
    c, _ = client
    # H0 unreported at its due boundary H1.  At H1+1800 H0 is filled (60 -> 0);
    # at H2 hour H1 becomes due unreported (0 -> 60); at H2+900 H1 is filled
    # with 12 M minutes (60 -> 12).  Review [H1, H2+1800).
    clock.set(H1 + 1800)
    post_hour(c, H0, statuses(("N", 60)))
    clock.set(H2 + 900)
    post_hour(c, H1, statuses(("M", 12)))
    r = review(c, H0, H2, H1, H2 + 1800)
    body = r.json()
    expected = (
        60 * 1800       # [H1, H1+1800): H0 missing
        + 0 * 1800      # [H1+1800, H2): caught up, H1 not yet due
        + 60 * 900      # [H2, H2+900): H1 due and unreported
        + 12 * 900      # [H2+900, H2+1800): H1 at 12 missing
    )
    assert body["missing_minute_seconds"] == expected
    assert body["peak_minutes"] == 60
    # Peak 60 is reached twice; the first occurrence (window start) wins.
    assert body["peak_at"] == iso_second(H1)


def test_enablement_exactly_at_review_start_has_no_no_history(client, clock):
    c, _ = client
    with sqlite3.connect(os.environ["COLDROOM_DB_PATH"]) as conn:
        conn.execute(
            "UPDATE review_state SET int_value=? WHERE key='enabled_at'", (H1,)
        )
        conn.execute("DELETE FROM archive_ledger")
    clock.set(H1 + 600)
    post_hour(c, H0, statuses(("N", 60)))
    r = review(c, H0, H1, H1, H2)
    body = r.json()
    assert body["no_history_intervals"] == []
    assert body["history_start"] == iso_second(H1)
    # 60 missing for 600 s, then filled for the remaining 3000 s.
    assert body["missing_minute_seconds"] == 60 * 600
    assert body["peak_minutes"] == 60


# ------------------------------------------------------------- isolation/validation
def test_rooms_are_isolated(client, clock):
    c, _ = client
    clock.set(H1 + 100)
    post_hour(c, H0, statuses(("N", 60)), room="room-a")
    r = review(c, H0, H1, H1, H2, room="room-b")
    body = r.json()
    # room-b has no archive at all.
    assert body["missing_minute_seconds"] == 60 * 3600
    assert body["peak_minutes"] == 60


def test_review_rejects_bad_ranges(client):
    c, _ = client
    base = {
        "cold_room": ROOM,
        "due_start": iso_hour(H0),
        "due_end": iso_hour(H1),
        "review_start": H1,
        "review_end": H2,
    }
    bad = dict(base, review_end=H1)
    assert c.get("/review/backlog", params=bad).status_code == 422
    bad = dict(base, due_end=iso_hour(H0))
    assert c.get("/review/backlog", params=bad).status_code == 422
    bad = dict(base, due_start="2026-01-01T00:30:00Z")
    assert c.get("/review/backlog", params=bad).status_code == 422
    bad = dict(base, review_start=iso_second(H1)[:-1] + ".500000Z")
    assert c.get("/review/backlog", params=bad).status_code == 422


def test_iso_review_instants_are_accepted(client):
    c, _ = client
    r = c.get(
        "/review/backlog",
        params={
            "cold_room": ROOM,
            "due_start": iso_hour(H0),
            "due_end": iso_hour(H1),
            "review_start": iso_second(H1),
            "review_end": iso_second(H2),
        },
    )
    assert r.status_code == 200


def test_one_review_reads_one_committed_snapshot(client, clock):
    """Concurrent re-reports must never produce an internally inconsistent review."""
    import threading
    import time

    c, _ = client
    clock.set(H1 - 50)
    post_hour(c, H0, statuses(("N", 60)))
    stop = threading.Event()
    errors: list[str] = []

    def reviewer():
        while not stop.is_set():
            r = review(c, H0, H1, H1, H2)
            if r.status_code != 200:
                errors.append(f"status {r.status_code}")
                continue
            body = r.json()
            # The hour is either fully clean (0) or carries the re-reported M
            # count; a torn read could mix revisions and break the invariant
            # peak == either endpoint level for a single-hour window.
            if body["peak_minutes"] not in (0, 4):
                errors.append(f"inconsistent peak={body['peak_minutes']}")

    thread = threading.Thread(target=reviewer)
    thread.start()
    try:
        tick = H1
        for _ in range(20):
            tick += 1
            clock.set(tick)
            post_hour(c, H0, statuses(("M", 4), ("N", 56)))
            tick += 1
            clock.set(tick)
            post_hour(c, H0, statuses(("N", 60)))
            time.sleep(0.005)
    finally:
        stop.set()
        thread.join(timeout=5)
    assert not errors, errors[:3]
