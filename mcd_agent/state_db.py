"""Shared SQLite policy for the durable MCD state database.

The agent has several independently owned stores in one SQLite file.  Keeping
their connection policy in one place is important: a single default-timeout
connection is enough to turn a long-lived WAL into a permanent lock convoy.
This module deliberately contains no destructive recovery operation.  Passive
checkpointing may give up immediately when a reader is active.
"""

from __future__ import annotations

import sqlite3
import fcntl
import os
from urllib.parse import unquote, urlsplit
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar


STATE_DB_TIMEOUT_SECONDS = 15.0
STATE_DB_BUSY_TIMEOUT_MS = 5000
STATE_DB_AUTOCHECKPOINT_PAGES = 1000
_T = TypeVar("_T")


def state_db_access_lease(path: str | Path, *, exclusive: bool = False, blocking: bool = True,
                          timeout: float = STATE_DB_TIMEOUT_SECONDS):
    """Keep recovery replacement mutually exclusive with writable store handles."""
    value = str(path)
    if value == ":memory:" or value.startswith("file::memory:"):
        return None
    if value.startswith("file:"):
        value = unquote(urlsplit(value).path)
    canonical = Path(value).resolve()
    lock_path = canonical.with_name(canonical.name + ".access.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    stream = os.fdopen(fd, "rb+")
    try:
        deadline = time.monotonic() + max(0.1, float(timeout))
        while True:
            try:
                fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if not blocking or time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
    except BaseException:
        stream.close()
        raise
    return stream


class _StateConnection(sqlite3.Connection):
    _state_access_lease = None

    def close(self) -> None:
        try:
            super().close()
        finally:
            lease, self._state_access_lease = self._state_access_lease, None
            if lease is not None:
                lease.close()


def configure_state_db_connection(
    conn: sqlite3.Connection,
    *,
    read_only: bool = False,
) -> sqlite3.Connection:
    """Apply the common, non-destructive connection policy."""

    # busy_timeout is connection-local, so every connection must set it.
    conn.execute(f"PRAGMA busy_timeout={STATE_DB_BUSY_TIMEOUT_MS}")
    if not read_only:
        try:
            conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.OperationalError:
            # A read-only/immutable or concurrently opened database can reject
            # the mode query; the caller still gets the timeout policy.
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
    """Open a state connection with the shared WAL/lock policy."""

    lease = None if read_only else state_db_access_lease(path, timeout=timeout)
    conn = None
    try:
        conn = sqlite3.connect(
            str(path),
            timeout=max(0.1, float(timeout)),
            check_same_thread=check_same_thread,
            uri=uri,
            factory=_StateConnection,
        )
        conn._state_access_lease = lease
        if row_factory is not None:
            conn.row_factory = row_factory
        return configure_state_db_connection(conn, read_only=read_only)
    except BaseException:
        if conn is not None:
            conn.close()
        elif lease is not None:
            lease.close()
        raise


def passive_checkpoint(conn: sqlite3.Connection) -> tuple[int, int, int] | None:
    """Attempt a non-blocking WAL checkpoint; never deletes or truncates WAL."""

    try:
        row = conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc).lower() or "busy" in str(exc).lower():
            return None
        raise
    if not row or len(row) < 3:
        return None
    return int(row[0]), int(row[1]), int(row[2])


def passive_checkpoint_path(path: str | Path) -> tuple[int, int, int] | None:
    """Checkpoint one state DB through a short-lived policy connection."""

    conn = connect_state_db(path)
    try:
        return passive_checkpoint(conn)
    finally:
        conn.close()


def is_transient_lock(exc: BaseException) -> bool:
    text = str(exc).lower()
    return isinstance(exc, sqlite3.OperationalError) and ("locked" in text or "busy" in text)


def with_lock_retry(
    operation: Callable[[], _T],
    *,
    attempts: int = 4,
    delays: tuple[float, ...] = (0.05, 0.1, 0.25),
    rollback: Callable[[], Any] | None = None,
) -> _T:
    """Retry only transient SQLite lock errors with bounded backoff."""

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
