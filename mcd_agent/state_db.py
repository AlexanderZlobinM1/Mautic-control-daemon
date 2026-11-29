"""Shared SQLite policy for the durable MCD state database."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

STATE_DB_TIMEOUT_SECONDS = 15.0
STATE_DB_BUSY_TIMEOUT_MS = 5000
STATE_DB_AUTOCHECKPOINT_PAGES = 1000
_T = TypeVar("_T")


def configure_state_db_connection(conn: sqlite3.Connection, *, read_only: bool = False) -> sqlite3.Connection:
    conn.execute(f"PRAGMA busy_timeout={STATE_DB_BUSY_TIMEOUT_MS}")
    if not read_only:
        try:
            conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.OperationalError:
            pass
        conn.execute(f"PRAGMA wal_autocheckpoint={STATE_DB_AUTOCHECKPOINT_PAGES}")
    return conn


def connect_state_db(
    path: str | Path,
    *,
    timeout: float = STATE_DB_TIMEOUT_SECONDS,
    check_same_thread: bool = False,
    row_factory: Any = None,
    uri: bool = False,
    read_only: bool = False,
) -> sqlite3.Connection:
    conn = sqlite3.connect(
        str(path),
        timeout=max(0.1, float(timeout)),
        check_same_thread=check_same_thread,
        uri=uri,
    )
    if row_factory is not None:
        conn.row_factory = row_factory
    return configure_state_db_connection(conn, read_only=read_only)


def passive_checkpoint(conn: sqlite3.Connection) -> tuple[int, int, int] | None:
    """Attempt a non-blocking checkpoint; never truncates or deletes WAL."""
    try:
        row = conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc).lower() or "busy" in str(exc).lower():
            return None
        raise
    if not row or len(row) < 3:
        return None
    return int(row[0]), int(row[1]), int(row[2])


def is_transient_lock(exc: BaseException) -> bool:
    text = str(exc).lower()
    return isinstance(exc, sqlite3.OperationalError) and ("locked" in text or "busy" in text)


def with_lock_retry(
    operation: Callable[[], _T], *, attempts: int = 4,
    delays: tuple[float, ...] = (0.05, 0.1, 0.25),
    rollback: Callable[[], Any] | None = None,
) -> _T:
    for attempt in range(max(1, int(attempts))):
        try:
            return operation()
        except sqlite3.OperationalError as exc:
            if not is_transient_lock(exc) or attempt + 1 >= max(1, int(attempts)):
                raise
            if rollback is not None:
                rollback()
            time.sleep(delays[min(attempt, len(delays) - 1)] if delays else 0.05)
    raise AssertionError("unreachable")
