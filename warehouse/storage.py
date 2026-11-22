"""SQLite schema, connection helpers and transaction boundaries.

Every mutation runs inside ``BEGIN IMMEDIATE``.  SQLite then grants the write
lock to exactly one transaction, which is what makes "uploads and seals take
effect in commit order" true, and what lets a reversal + re-booking be
committed together or not at all.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager

from .errors import BusyError

SCHEMA = """
CREATE TABLE IF NOT EXISTS state (
    id                  INTEGER PRIMARY KEY CHECK (id = 1),
    first_pending_month TEXT NOT NULL,
    current_pending_month TEXT NOT NULL,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tickets (
    ticket_no        TEXT PRIMARY KEY,
    collection_month TEXT NOT NULL,
    current_revision INTEGER NOT NULL CHECK (current_revision >= 1),
    street           TEXT NOT NULL,
    weight_grams     INTEGER NOT NULL CHECK (weight_grams >= 0),
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS batches (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    filename       TEXT NOT NULL,
    pending_month  TEXT NOT NULL,
    uploaded_at    TEXT NOT NULL,
    row_count      INTEGER NOT NULL,
    new_count      INTEGER NOT NULL,
    corrected_count INTEGER NOT NULL,
    noop_count     INTEGER NOT NULL,
    digest         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bookings (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id         INTEGER NOT NULL REFERENCES batches(id),
    ticket_no        TEXT NOT NULL REFERENCES tickets(ticket_no),
    revision         INTEGER NOT NULL,
    target_month     TEXT NOT NULL,
    collection_month TEXT NOT NULL,
    street           TEXT NOT NULL,
    grams            INTEGER NOT NULL,
    kind             TEXT NOT NULL CHECK (kind IN ('book', 'reverse')),
    created_at       TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_bookings_target
    ON bookings (target_month, street);
CREATE INDEX IF NOT EXISTS idx_bookings_ticket
    ON bookings (ticket_no, id);

CREATE TABLE IF NOT EXISTS snapshots (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    month                  TEXT NOT NULL UNIQUE,
    seq                    INTEGER NOT NULL UNIQUE,
    sealed_at              TEXT NOT NULL,
    total_current_grams    INTEGER NOT NULL,
    total_adjustment_grams INTEGER NOT NULL,
    total_grams            INTEGER NOT NULL,
    payload_json           TEXT NOT NULL
);

-- Paper ticket numbers claimed ("领用") by the data clerks.  A ticket
-- number is the prefix plus six serial digits; ranges of one prefix may
-- not overlap.  Reconciliation lists claimed numbers that are neither
-- booked nor voided as outstanding ("待追单").
CREATE TABLE IF NOT EXISTS ticket_ranges (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    prefix       TEXT NOT NULL,
    start_serial INTEGER NOT NULL CHECK (start_serial BETWEEN 0 AND 999999),
    end_serial   INTEGER NOT NULL CHECK (end_serial BETWEEN 0 AND 999999),
    note         TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL,
    CHECK (start_serial <= end_serial)
);

CREATE INDEX IF NOT EXISTS idx_ticket_ranges_prefix
    ON ticket_ranges (prefix, start_serial);

-- One audit row per void registration.  A registration covers a contiguous
-- run of serials under one prefix, so storing ranges keeps a large void
-- (say 100 000 tickets) to a single row.  A serial may be voided only once
-- and only while it is still outstanding.
CREATE TABLE IF NOT EXISTS void_ranges (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    prefix       TEXT NOT NULL,
    start_serial INTEGER NOT NULL CHECK (start_serial BETWEEN 0 AND 999999),
    end_serial   INTEGER NOT NULL CHECK (end_serial BETWEEN 0 AND 999999),
    reason       TEXT NOT NULL,
    ticket_count INTEGER NOT NULL,
    voided_at    TEXT NOT NULL,
    CHECK (start_serial <= end_serial)
);

CREATE INDEX IF NOT EXISTS idx_void_ranges_prefix
    ON void_ranges (prefix, start_serial);
"""


def resolve_db_path(data_dir: str | None = None) -> str:
    explicit = os.environ.get("LEDGER_DB")
    if explicit:
        return explicit
    base = data_dir or os.environ.get("DATA_DIR") or "data"
    return os.path.join(base, "ledger.db")


def connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def ensure_schema(db_path: str) -> None:
    parent = os.path.dirname(os.path.abspath(db_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.executescript(SCHEMA)
    finally:
        conn.close()


def _rollback_quietly(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("ROLLBACK")
    except sqlite3.Error:
        pass


@contextmanager
def write_tx(db_path: str):
    """Serialised write transaction; rolls back on any exception."""

    conn = connect(db_path)
    try:
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                raise BusyError("数据库正忙，本次操作未写入任何数据，请稍后重试") from exc
            raise
        try:
            yield conn
        except sqlite3.OperationalError as exc:
            _rollback_quietly(conn)
            if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                raise BusyError("数据库正忙，本次操作未写入任何数据，请稍后重试") from exc
            raise
        except BaseException:
            _rollback_quietly(conn)
            raise
        else:
            try:
                conn.execute("COMMIT")
            except sqlite3.Error as exc:
                _rollback_quietly(conn)
                if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                    raise BusyError("数据库正忙，本次操作未提交") from exc
                raise
    finally:
        conn.close()


@contextmanager
def read_tx(db_path: str):
    """Consistent read snapshot across several SELECTs (WAL)."""

    conn = connect(db_path)
    try:
        conn.execute("BEGIN")
        yield conn
    finally:
        try:
            conn.execute("COMMIT")
        except sqlite3.Error:
            pass
        conn.close()
