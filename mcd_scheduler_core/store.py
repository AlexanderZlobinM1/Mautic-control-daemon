"""Thread-safe local task storage shared with the existing scheduler."""

from __future__ import annotations

from collections.abc import Callable
from functools import wraps
import json
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any

from mcd_scheduler_core import sqlite_lifecycle
from mcd_scheduler_core.model import RunningTask
from mcd_scheduler_core.state_db import connect_state_db, passive_checkpoint


def serialize_store_access(method: Callable[..., Any]) -> Callable[..., Any]:
    """Prevent overlapping operations on the store's shared connection."""

    @wraps(method)
    def serialized(self: SQLiteTaskStore, *args: Any, **kwargs: Any) -> Any:
        with self._db_lock:
            return method(self, *args, **kwargs)

    return serialized


class SQLiteTaskStore:
    def __init__(self, path: str, *, read_only: bool = False) -> None:
        self.path = path
        self._db_lock = threading.RLock()
        self._read_only = read_only
        if read_only:
            self.conn = connect_state_db(Path(path).absolute().as_uri() + "?mode=ro", uri=True, read_only=True,
                                         check_same_thread=False, row_factory=sqlite3.Row)
            return
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = connect_state_db(path, check_same_thread=False, row_factory=sqlite3.Row)
        try:
            sqlite_lifecycle.initialize(self.conn)
        except BaseException:
            self.conn.close()
            raise

    @serialize_store_access
    def close(self) -> None:
        try:
            if not self._read_only:
                passive_checkpoint(self.conn)
        except sqlite3.Error:
            pass
        finally:
            self.conn.close()

    @serialize_store_access
    def _sqlite_fetchall_dicts(self, sql: str, params: tuple[object, ...] = ()) -> list[dict[str, object]]:
        return [dict(row) for row in self.conn.execute(sql, params)]

    @serialize_store_access
    def add_running(self, task: RunningTask) -> int:
        return sqlite_lifecycle.add_running(self.conn, task)

    @serialize_store_access
    def finish(
        self, row_id: int, state: str, rc: int | None, note: str | None, *, finished_at: float | None = None,
    ) -> None:
        sqlite_lifecycle.finish(self.conn, row_id, state, rc, note, time.time() if finished_at is None else finished_at)

    @serialize_store_access
    def running_rows(self) -> list[dict[str, object]]:
        return self._sqlite_fetchall_dicts("SELECT * FROM tasks WHERE state='running' ORDER BY id ASC")

    @serialize_store_access
    def running_rows_for_root(self, root: str) -> list[dict[str, object]]:
        root = str(root or "").strip()
        if not root:
            return []
        return self._sqlite_fetchall_dicts(
            "SELECT * FROM tasks WHERE root=? AND state='running' ORDER BY id ASC", (root,),
        )

    @serialize_store_access
    def running_count(self) -> int:
        row = self.conn.execute("SELECT COUNT(*) AS cnt FROM tasks WHERE state='running'").fetchone()
        return int(row["cnt"] if row else 0)

    @serialize_store_access
    def running_task_summaries(self) -> list[dict[str, object]]:
        return self._sqlite_fetchall_dicts(
            "SELECT id, root, task_type, entity_id, pid, command_str FROM tasks WHERE state='running' ORDER BY id ASC"
        )

    @serialize_store_access
    def has_running_task_key(self, task_key: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 AS present FROM tasks WHERE state='running' AND task_key=? LIMIT 1", (str(task_key),),
        ).fetchone()
        return bool(row)

    @serialize_store_access
    def last_task_started_at(self, task_key: str) -> float:
        row = self.conn.execute(
            "SELECT MAX(started_at) AS started_at FROM tasks WHERE task_key=?", (str(task_key),),
        ).fetchone()
        return float((row["started_at"] if row else 0.0) or 0.0)

    @serialize_store_access
    def put_runtime_sync(self, key: str, payload: dict[str, object], *, updated_at: float | None = None) -> None:
        self.conn.execute(
            """
            INSERT INTO runtime_sync(key, payload_json, updated_at) VALUES(?,?,?)
            ON CONFLICT(key) DO UPDATE SET payload_json=excluded.payload_json, updated_at=excluded.updated_at
            """,
            (str(key), json.dumps(payload, ensure_ascii=False), time.time() if updated_at is None else updated_at),
        )
        self.conn.commit()

    @serialize_store_access
    def get_runtime_sync(self, key: str) -> dict[str, object] | None:
        row = self.conn.execute(
            "SELECT payload_json FROM runtime_sync WHERE key=? LIMIT 1", (str(key),),
        ).fetchone()
        if not row:
            return None
        raw = str(row["payload_json"] or "").strip()
        if not raw:
            return None
        try:
            payload = json.loads(raw)
        except ValueError:
            return None
        return payload if isinstance(payload, dict) else None

    @serialize_store_access
    def enqueue_bound_request(
        self, *, root: str, task_type: str, entity_id: int | None, command_str: str, timeout_sec: int,
        subject_id: str, request_key: str, requested_at: float | None = None,
    ) -> int:
        return sqlite_lifecycle.enqueue_bound(
            self.conn, root=str(root), task_type=str(task_type), entity_id=entity_id,
            command_str=str(command_str), timeout_sec=int(timeout_sec), subject_id=subject_id,
            request_key=request_key, requested_at=time.time() if requested_at is None else requested_at,
        )

    @serialize_store_access
    def pending_manual_requests(
        self, root: str | None, limit: int = 32, *,
        task_type: str | None = None, exclude_task_type: str | None = None,
    ) -> list[dict[str, object]]:
        clauses = ["status='pending'"]
        params: list[str | int] = []
        if root is not None:
            clauses.append("root=?")
            params.append(str(root))
        if task_type is not None:
            clauses.append("task_type=?")
            params.append(task_type)
        if exclude_task_type is not None:
            clauses.append("task_type<>?")
            params.append(exclude_task_type)
        params.append(max(1, int(limit)))
        return self._sqlite_fetchall_dicts(
            f"SELECT * FROM manual_requests WHERE {' AND '.join(clauses)} "
            "ORDER BY requested_at ASC, id ASC LIMIT ?",
            tuple(params),
        )

    @serialize_store_access
    def has_serial_work(self, lane: str, task_type: str) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM manual_requests WHERE root=? AND task_type=? "
            "AND status IN ('pending','launched') LIMIT 1",
            (lane, task_type),
        ).fetchone() is not None

    @serialize_store_access
    def claim_serial_request(self, lane: str, task_type: str) -> dict[str, Any] | None:
        """Claim FIFO work for the caller holding the lane's exclusive lease."""
        now = time.time()
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            self.conn.execute(
                "UPDATE manual_requests SET status='failed', note='execution_outcome_unknown', finished_at=? "
                "WHERE root=? AND task_type=? AND status='launched'",
                (now, lane, task_type),
            )
            row = self.conn.execute(
                "SELECT id,command_str FROM manual_requests WHERE root=? AND task_type=? "
                "AND status='pending' ORDER BY requested_at,id LIMIT 1",
                (lane, task_type),
            ).fetchone()
            if row is None:
                return None
            self.conn.execute(
                "UPDATE manual_requests SET status='launched', launched_at=? WHERE id=?",
                (now, row["id"]),
            )
            return dict(row)

    @serialize_store_access
    def manual_request_outcome(self, request_id: int) -> tuple[str, str | None] | None:
        row = self.conn.execute("SELECT status,note FROM manual_requests WHERE id=?", (request_id,)).fetchone()
        return (str(row["status"]), row["note"]) if row is not None else None

    @serialize_store_access
    def get_manual_request_status(self, req_id: int) -> str | None:
        row = self.conn.execute("SELECT status FROM manual_requests WHERE id=? LIMIT 1", (int(req_id),)).fetchone()
        return str(row["status"]) if row else None

    @serialize_store_access
    def cancel_manual_request(
        self, req_id: int, note: str, *, finished_at: float | None = None,
    ) -> bool:
        with self.conn:
            result = self.conn.execute(
                "UPDATE manual_requests SET status='cancelled', note=?, finished_at=? WHERE id=? AND status='pending'",
                (str(note), time.time() if finished_at is None else finished_at, int(req_id)),
            )
            return int(result.rowcount or 0) > 0

    @serialize_store_access
    def mark_manual_request_launched(self, req_id: int, task_key: str, *, launched_at: float | None = None) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE manual_requests SET status='launched', task_key=?, launched_at=?, note=NULL "
                "WHERE id=? AND status='pending'",
                (str(task_key), time.time() if launched_at is None else launched_at, int(req_id)),
            )

    @serialize_store_access
    def finish_manual_request(
        self, req_id: int, status: str, note: str | None = None, *, finished_at: float | None = None,
    ) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE manual_requests SET status=?, note=?, finished_at=? WHERE id=? AND status IN ('pending','launched')",
                (str(status), note, time.time() if finished_at is None else finished_at, int(req_id)),
            )
