"""SQLite storage for the cold-room archive.

The database only keeps what the query endpoint needs:
  * one row per (cold_room, hour_start) holding the 60 submitted statuses as a
    compact string (``N`` normal, ``T`` over-temperature, ``M`` missing report);
  * a per-hour "revision" (commit counter, bumped when an hour is re-reported)
    and the commit timestamp, for auditing corrections.

Backlog review additionally keeps:
  * ``archive_ledger``: one append-only row per committed hour submission,
    stamped with the UTC epoch *second* of the commit and the number of missing
    (``M``) minutes that submission carries.  Re-reports land in the same
    transaction as the hour row they replace, so a failed correction never
    reaches the ledger.  Several commits inside the same wall-clock second keep
    their submission order through the auto-incrementing ``id``; review folds
    them with "last committed state wins".
  * ``review_state``: the UTC second at which backlog review was first enabled.
    For a database created before review existed, every hour already archived
    at that moment is snapshotted into the ledger as a baseline; earlier
    history is reported as having no archive record.  The marker lives in the
    database, so a service restart never resets it.

Writes are serialised through a process-wide ``threading.Lock``; SQLite itself
runs in WAL mode so readers and the writer can interleave safely.  A whole-hour
re-report replaces the row in one transaction, so it either fully applies (new
archive) or fully rolls back (old archive stays).
"""

from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from typing import Iterator

from . import timeutil

STATUS_CODES = ("N", "T", "M")
HOUR_MINUTES = 60

DEFAULT_DB_PATH = os.environ.get("COLDROOM_DB_PATH", "coldroom.sqlite3")


class Archive:
    """Thin, thread-safe wrapper around the SQLite archive."""

    def __init__(self, path: str = DEFAULT_DB_PATH) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._init_schema()

    # ------------------------------------------------------------------ setup
    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        """Create tables and, once in the database's lifetime, enable review.

        Everything runs in one serialised write transaction: either the review
        marker and the baseline ledger rows are all in force together, or none
        of them are (the archive then keeps behaving exactly as before).
        """
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute("PRAGMA foreign_keys=ON")
                conn.execute("BEGIN IMMEDIATE")
                # Individual execute() calls (not executescript, which would
                # implicitly commit the open transaction) keep schema setup and
                # the review baseline in one atomic transaction.
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS hour_archive (
                        cold_room    TEXT    NOT NULL,
                        hour_start   INTEGER NOT NULL,   -- absolute minute index, UTC
                        statuses     TEXT    NOT NULL,   -- 60 chars from {N,T,M}
                        revision     INTEGER NOT NULL,   -- bumped on every commit
                        updated_at   TEXT    NOT NULL,   -- ISO-8601 UTC
                        PRIMARY KEY (cold_room, hour_start)
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_hour_archive_room "
                    "ON hour_archive (cold_room, hour_start)"
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS archive_ledger (
                        id            INTEGER PRIMARY KEY AUTOINCREMENT,
                        cold_room     TEXT    NOT NULL,
                        hour_start    INTEGER NOT NULL,   -- absolute minute index, UTC
                        commit_second INTEGER NOT NULL,   -- UTC epoch second of the commit
                        missing_minutes INTEGER NOT NULL, -- count of M in that committed state
                        revision      INTEGER NOT NULL
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_ledger_room_second "
                    "ON archive_ledger (cold_room, commit_second)"
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS review_state (
                        key        TEXT PRIMARY KEY,
                        int_value INTEGER NOT NULL,
                        text_value TEXT
                    )
                    """
                )
                already = conn.execute(
                    "SELECT int_value FROM review_state WHERE key='enabled_at'"
                ).fetchone()
                if already is None:
                    enabled_at = timeutil.utc_now_second()
                    # Baseline: every hour archived before review existed starts
                    # its ledger history at this exact committed state.
                    conn.execute(
                        "INSERT INTO archive_ledger "
                        "(cold_room, hour_start, commit_second, missing_minutes, revision) "
                        "SELECT cold_room, hour_start, ?, "
                        "LENGTH(statuses) - LENGTH(REPLACE(statuses, 'M', '')), revision "
                        "FROM hour_archive",
                        (enabled_at,),
                    )
                    conn.execute(
                        "INSERT INTO review_state (key, int_value, text_value) "
                        "VALUES ('enabled_at', ?, ?)",
                        (enabled_at, "UTC epoch second at which backlog review was enabled"),
                    )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    # ------------------------------------------------------------ transactions
    @contextmanager
    def write_transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                yield conn
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    @contextmanager
    def read_snapshot(self) -> Iterator[sqlite3.Connection]:
        """Yield a connection pinned to one committed state for the whole read.

        ``SELECT 1`` opens the deferred transaction's read snapshot immediately,
        so every statement the caller runs against this connection observes
        exactly one commit -- never a mix of pre- and post-correction hours.
        """
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                conn.execute("SELECT 1")
                yield conn
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    # ---------------------------------------------------------------- queries
    def hour_rows(
        self, conn: sqlite3.Connection, cold_room: str, first_hour: int, last_hour: int
    ) -> list[sqlite3.Row]:
        """Query rows on an already-open snapshot (used by the window evaluator)."""
        return conn.execute(
            "SELECT hour_start, statuses FROM hour_archive "
            "WHERE cold_room=? AND hour_start BETWEEN ? AND ? "
            "ORDER BY hour_start",
            (cold_room, first_hour, last_hour),
        ).fetchall()

    def get_hour(self, cold_room: str, hour_start: int) -> sqlite3.Row | None:
        with self.read_snapshot() as conn:
            return conn.execute(
                "SELECT * FROM hour_archive WHERE cold_room=? AND hour_start=?",
                (cold_room, hour_start),
            ).fetchone()

    # ------------------------------------------------------------ review ledger
    def append_ledger(
        self,
        conn: sqlite3.Connection,
        cold_room: str,
        hour_start: int,
        commit_second: int,
        missing_minutes: int,
        revision: int,
    ) -> None:
        """Append a ledger row inside an already-open write transaction."""
        conn.execute(
            "INSERT INTO archive_ledger "
            "(cold_room, hour_start, commit_second, missing_minutes, revision) "
            "VALUES (?, ?, ?, ?, ?)",
            (cold_room, hour_start, commit_second, missing_minutes, revision),
        )

    def review_enabled_at(self) -> int:
        """UTC epoch second at which backlog review was (first) enabled."""
        with self.read_snapshot() as conn:
            row = conn.execute(
                "SELECT int_value FROM review_state WHERE key='enabled_at'"
            ).fetchone()
        # _init_schema always inserts the marker before this can be reached.
        return int(row["int_value"])

    def ledger_rows(
        self, conn: sqlite3.Connection, cold_room: str, before_second: int
    ) -> list[sqlite3.Row]:
        """All committed ledger states for a room with ``commit_second < before``.

        Runs on an already-open snapshot, so one review never mixes states from
        different commits.  Rows are ordered by commit second and, within one
        second, by insertion order -- the order in which commits finalised.
        """
        return conn.execute(
            "SELECT hour_start, commit_second, missing_minutes, revision "
            "FROM archive_ledger "
            "WHERE cold_room=? AND commit_second < ? "
            "ORDER BY commit_second, id",
            (cold_room, before_second),
        ).fetchall()
