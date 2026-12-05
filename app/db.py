"""SQLite storage for the cold-room archive.

The database only keeps what the query endpoint needs:
  * one row per (cold_room, hour_start) holding the 60 submitted statuses as a
    compact string (``N`` normal, ``T`` over-temperature, ``M`` missing report);
  * a per-hour "revision" (commit counter, bumped when an hour is re-reported)
    and the commit timestamp, for auditing corrections.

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
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS hour_archive (
                    cold_room    TEXT    NOT NULL,
                    hour_start   INTEGER NOT NULL,   -- absolute minute index, UTC
                    statuses     TEXT    NOT NULL,   -- 60 chars from {N,T,M}
                    revision     INTEGER NOT NULL,   -- bumped on every commit
                    updated_at   TEXT    NOT NULL,   -- ISO-8601 UTC
                    PRIMARY KEY (cold_room, hour_start)
                );
                CREATE INDEX IF NOT EXISTS idx_hour_archive_room
                    ON hour_archive (cold_room, hour_start);
                """
            )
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
