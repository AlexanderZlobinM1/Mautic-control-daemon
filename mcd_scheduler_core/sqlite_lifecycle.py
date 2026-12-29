from __future__ import annotations

import sqlite3

from mcd_scheduler_core.model import RunningTask


def initialize(conn: sqlite3.Connection) -> None:
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tasks (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              root TEXT NOT NULL,
              task_key TEXT NOT NULL,
              task_type TEXT NOT NULL,
              entity_id INTEGER,
              command_str TEXT NOT NULL,
              pid INTEGER NOT NULL,
              timeout_sec INTEGER NOT NULL,
              attempts INTEGER NOT NULL DEFAULT 1,
              manual_request_id INTEGER,
              state TEXT NOT NULL,
              note TEXT,
              started_at REAL NOT NULL,
              finished_at REAL,
              rc INTEGER
            )
            """
        )
        _ensure_column(conn, "tasks", "manual_request_id", "ALTER TABLE tasks ADD COLUMN manual_request_id INTEGER")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_running ON tasks(state, root, task_type)")
        conn.execute("DROP INDEX IF EXISTS idx_tasks_task_key_running")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_task_key_started ON tasks(task_key, started_at)")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS weight_cache (
              kind TEXT NOT NULL,
              root TEXT NOT NULL,
              entity_id INTEGER NOT NULL,
              weight REAL NOT NULL,
              computed_at REAL NOT NULL,
              PRIMARY KEY(kind, root, entity_id)
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_weight_cache_lookup ON weight_cache(kind, root, computed_at)")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS runtime_sync (
              key TEXT PRIMARY KEY,
              payload_json TEXT NOT NULL,
              updated_at REAL NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS manual_requests (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              root TEXT NOT NULL,
              task_type TEXT NOT NULL,
              entity_id INTEGER,
              command_str TEXT NOT NULL,
              timeout_sec INTEGER NOT NULL,
              status TEXT NOT NULL DEFAULT 'pending',
              note TEXT,
              task_key TEXT,
              requested_at REAL NOT NULL,
              launched_at REAL,
              finished_at REAL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_manual_requests_pending ON manual_requests(status, root, requested_at)"
        )
        _ensure_column(conn, "manual_requests", "request_key", "ALTER TABLE manual_requests ADD COLUMN request_key TEXT")
        _ensure_column(conn, "manual_requests", "request_instance_uid", "ALTER TABLE manual_requests ADD COLUMN request_instance_uid TEXT")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_manual_request_key ON manual_requests(request_key)")


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, ddl: str) -> None:
    cur = conn.execute(f"PRAGMA table_info({table})")
    if column not in {str(row[1]) for row in cur.fetchall()}:
        conn.execute(ddl)


def add_running(conn: sqlite3.Connection, task: RunningTask) -> int:
    with conn:
        curs = conn.execute(
            """INSERT INTO tasks (
                 root,task_key,task_type,entity_id,command_str,pid,timeout_sec,attempts,
                 manual_request_id,state,started_at
               ) VALUES (?,?,?,?,?,?,?,?,?,'running',?)""",
            (task.root, task.task_key, task.task_type, task.entity_id, task.command_str,
             task.pid, task.timeout_sec, task.attempts, task.manual_request_id, task.started_at),
        )
        return int(curs.lastrowid)


def finish(
    conn: sqlite3.Connection, row_id: int, state: str, rc: int | None, note: str | None, finished_at: float,
) -> None:
    with conn:
        conn.execute(
            "UPDATE tasks SET state=?,rc=?,note=?,finished_at=? WHERE id=?",
            (state, rc, note, finished_at, int(row_id)),
        )


def enqueue_bound(
    conn: sqlite3.Connection, *, root: str, task_type: str, entity_id: int | None,
    command_str: str, timeout_sec: int, subject_id: str, request_key: str, requested_at: float,
) -> int:
    # Compatibility column carries an opaque provider subject identifier.
    binding = (root, task_type, entity_id, command_str, timeout_sec, subject_id)
    with conn:
        conn.execute(
            """INSERT INTO manual_requests (
                 root,task_type,entity_id,command_str,timeout_sec,request_instance_uid,
                 request_key,status,requested_at
               ) VALUES (?,?,?,?,?,?,?,'pending',?) ON CONFLICT(request_key) DO NOTHING""",
            (*binding, request_key, requested_at),
        )
        row = conn.execute(
            """SELECT root,task_type,entity_id,command_str,timeout_sec,request_instance_uid,id
               FROM manual_requests WHERE request_key=?""", (request_key,),
        ).fetchone()
        if row is None or tuple(row)[:-1] != binding:
            raise ValueError("manual_request_binding_mismatch")
        return int(row[-1])


def read_bound(conn: sqlite3.Connection, request_key: str) -> dict[str, object] | None:
    columns = {row[1] for row in conn.execute("PRAGMA table_info(manual_requests)")}
    if "request_key" not in columns:
        return None
    fields = ("id", "task_type", "entity_id", "status", "launched_at", "finished_at", "note")
    row = conn.execute(
        "SELECT id,task_type,entity_id,status,launched_at,finished_at,note FROM manual_requests WHERE request_key=?",
        (request_key,),
    ).fetchone()
    return dict(zip(fields, row)) if row is not None else None
