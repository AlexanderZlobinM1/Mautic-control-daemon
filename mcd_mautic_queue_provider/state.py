"""Mautic runtime compatibility store and optional MySQL-backed state."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
import gzip
import hashlib
import json
import logging
from pathlib import Path
import sqlite3
import time

from pymysql import MySQLError

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX development environments
    fcntl = None

from mcd_agent.cluster_routing import cluster_local_identity_values
from mcd_agent.config import AgentConfig
from mcd_agent.host_identity import resolve_agent_identity
from mcd_agent.state_backend import (
    ensure_mysql_state_schema,
    mysql_state_connection,
    mysql_state_enabled,
    mysql_state_table_names,
    normalized_state_backend,
)
from mcd_scheduler_core import sqlite_lifecycle
from mcd_scheduler_core.model import RunningTask
from mcd_scheduler_core.store import SQLiteTaskStore, serialize_store_access as _task_store_serialized


def state_node_id(cfg: AgentConfig | None) -> str:
    if cfg is None:
        return "local-node"
    ident = resolve_agent_identity(cfg)
    for key in (
        "local_hostname",
        "effective_hostname",
        "configured_host_name",
        "effective_mcc_host_name",
    ):
        raw = str(ident.get(key) or "").strip()
        if raw:
            return raw[:191]
    return "unknown-host"


_BOUND_INSTANCE_NOTE = "mcd-bound-instance:"


def _bound_request_record(request_key: str) -> str:
    return "manual-request:" + hashlib.sha256(request_key.encode()).hexdigest()


class HybridTaskStore(SQLiteTaskStore):
    def __init__(
        self, path: str, cfg: AgentConfig | None = None, *,
        node_identity: Callable[[AgentConfig | None], str] = state_node_id, migrate: bool = True, read_only: bool = False,
    ) -> None:
        self.cfg = cfg
        super().__init__(path, read_only=read_only)
        self._node_id = node_identity(cfg)
        aliases = {str(self._node_id or "").strip()}
        if cfg is not None:
            try:
                aliases.update(cluster_local_identity_values(cfg))
            except Exception:
                pass
        self._node_aliases = {x.strip() for x in aliases if str(x or "").strip()}
        self._node_aliases_lc = {x.lower() for x in self._node_aliases}

        self._mysql_mode = bool(
            cfg is not None
            and normalized_state_backend(cfg) == "mysql_hybrid"
            and mysql_state_enabled(cfg)
        )
        self._mysql_tables = mysql_state_table_names(cfg) if self._mysql_mode and cfg is not None else {}
        self._mysql_conn = None
        self._mysql_retry_after_ts = 0.0
        if self._mysql_mode:
            if self.cfg is not None:
                try:
                    ensure_mysql_state_schema(self.cfg)
                except Exception:
                    self._mysql_mark_error()
            if migrate and not read_only and self._mysql_available(force_probe=True) and self._migrate_sqlite_to_mysql_once():
                self._sqlite_prune_for_failover()

    @_task_store_serialized
    def close(self) -> None:
        try:
            if self._mysql_conn is not None:
                self._mysql_conn.close()
        except Exception:
            pass
        self._mysql_conn = None
        try:
            super().close()
        except Exception:
            pass

    def _is_local_host_alias(self, host_name: str | None) -> bool:
        host_lc = str(host_name or "").strip().lower()
        return bool(host_lc and host_lc in self._node_aliases_lc)

    def _mysql_alias_where(self) -> tuple[str, tuple[str, ...]]:
        aliases = tuple(sorted(self._node_aliases or {self._node_id}))
        placeholders = ",".join(["%s"] * len(aliases))
        return placeholders, aliases

    @_task_store_serialized
    def _mysql_mark_error(self) -> None:
        self._mysql_retry_after_ts = time.time() + 15.0
        try:
            if self._mysql_conn is not None:
                self._mysql_conn.close()
        except Exception:
            pass
        self._mysql_conn = None

    @_task_store_serialized
    def _mysql_available(self, *, force_probe: bool = False) -> bool:
        if not self._mysql_mode or self.cfg is None:
            return False
        now = time.time()
        if not force_probe and now < self._mysql_retry_after_ts:
            return False
        if self._mysql_conn is not None:
            try:
                self._mysql_conn.ping(reconnect=True)
                return True
            except Exception:
                self._mysql_mark_error()
        try:
            self._mysql_conn = mysql_state_connection(self.cfg)
            self._mysql_retry_after_ts = 0.0
            return True
        except Exception:
            self._mysql_mark_error()
            return False

    @_task_store_serialized
    def _mysql_query(self, sql: str, params: tuple[object, ...] = ()) -> list[dict[str, object]]:
        if not self._mysql_available():
            raise RuntimeError("mysql_unavailable")
        assert self._mysql_conn is not None
        try:
            with self._mysql_conn.cursor() as cur:
                cur.execute(sql, params)
                rows = cur.fetchall() or []
                return [dict(r) for r in rows if isinstance(r, dict)]
        except Exception:
            self._mysql_mark_error()
            raise

    @_task_store_serialized
    def _mysql_exec(self, sql: str, params: tuple[object, ...] = ()) -> tuple[int, int]:
        if not self._mysql_available():
            raise RuntimeError("mysql_unavailable")
        assert self._mysql_conn is not None
        try:
            with self._mysql_conn.cursor() as cur:
                cur.execute(sql, params)
                return int(cur.lastrowid or 0), int(cur.rowcount or 0)
        except Exception:
            self._mysql_mark_error()
            raise

    @_task_store_serialized
    def _mysql_exec_many(self, sql: str, params: list[tuple[object, ...]]) -> int:
        if not params:
            return 0
        if not self._mysql_available():
            raise RuntimeError("mysql_unavailable")
        assert self._mysql_conn is not None
        try:
            with self._mysql_conn.cursor() as cur:
                cur.executemany(sql, params)
                return int(cur.rowcount or 0)
        except Exception:
            self._mysql_mark_error()
            raise

    @_task_store_serialized
    def _sqlite_prune_for_failover(self) -> None:
        """In mysql mode keep only minimum local fallback footprint."""
        if not self._mysql_mode:
            return
        try:
            self.conn.execute("DELETE FROM tasks WHERE state!='running'")
            self.conn.execute(
                "DELETE FROM manual_requests WHERE request_key IS NULL AND status NOT IN ('pending','launched')"
            )
            self.conn.execute("DELETE FROM weight_cache")
            # Keep only bounded current-state keys needed for failover. Logical
            # issues use one overwritten key per instance, never an append-only
            # journal in the legacy shadow.
            self.conn.execute(
                """
                DELETE FROM runtime_sync
                WHERE key NOT IN ('taskstore_mysql_migrated_v1', 'local_runtime', 'local_runtime_push_pending', 'local_runtime_accepted', 'local_runtime_metadata', 'mcc_runtime', 'mcc_runtime_metadata')
                  AND key NOT LIKE 'logical_issues:v1:%'
                """
            )
            self.conn.commit()
        except Exception:
            pass

    @_task_store_serialized
    def sync_sqlite_running_shadow(self) -> dict[str, int]:
        """
        Keep the local SQLite failover shadow aligned with MySQL running rows.

        Signals and some local diagnostics read the SQLite shadow directly, so in
        mysql_hybrid mode we periodically resync it from the authoritative MySQL
        task table and drop orphaned/stale local rows.
        """
        stats = {"mysql_rows": 0, "sqlite_before": 0, "sqlite_after": 0, "replaced": 0}
        if not self._mysql_mode:
            return stats
        tasks_table = self._mysql_tables.get("tasks", "")
        if not tasks_table or not self._mysql_available():
            return stats
        try:
            rows = self._mysql_query(
                f"""
                SELECT id, root, task_key, task_type, entity_id, command_str, pid, timeout_sec, attempts, manual_request_id, state, started_at
                FROM `{tasks_table}`
                WHERE host_name=%s AND state='running'
                ORDER BY id ASC
                """,
                (self._node_id,),
            )
        except Exception:
            return stats

        try:
            row = self.conn.execute("SELECT COUNT(*) AS cnt FROM tasks").fetchone()
            stats["sqlite_before"] = int(row["cnt"] if row else 0)
            self.conn.execute("DELETE FROM tasks")
            if rows:
                self.conn.executemany(
                    """
                    INSERT OR REPLACE INTO tasks(
                      id, root, task_key, task_type, entity_id, command_str, pid, timeout_sec, attempts, manual_request_id, state, started_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    [
                        (
                            int(r.get("id") or 0),
                            str(r.get("root") or ""),
                            str(r.get("task_key") or ""),
                            str(r.get("task_type") or ""),
                            r.get("entity_id"),
                            str(r.get("command_str") or ""),
                            int(r.get("pid") or 0),
                            int(r.get("timeout_sec") or 0),
                            int(r.get("attempts") or 1),
                            r.get("manual_request_id"),
                            "running",
                            float(r.get("started_at") or 0.0),
                        )
                        for r in rows
                    ],
                )
            self.conn.commit()
            row = self.conn.execute("SELECT COUNT(*) AS cnt FROM tasks").fetchone()
            stats["mysql_rows"] = len(rows)
            stats["sqlite_after"] = int(row["cnt"] if row else 0)
            stats["replaced"] = max(stats["sqlite_before"], stats["sqlite_after"])
        except Exception:
            try:
                self.conn.rollback()
            except Exception:
                pass
        return stats

    @_task_store_serialized
    def _migrate_sqlite_to_mysql_once(self) -> bool:
        if not self._mysql_mode:
            return False
        marker = self.conn.execute(
            "SELECT payload_json FROM runtime_sync WHERE key='taskstore_mysql_migrated_v1' LIMIT 1"
        ).fetchone()
        if marker:
            raw = str(marker["payload_json"] or "")
            try:
                payload = json.loads(raw) if raw else {}
            except Exception:
                payload = {}
            if str(payload.get("status") or "").strip().lower() == "ok":
                return True
        if not self._mysql_available():
            return False

        tasks_table = self._mysql_tables.get("tasks", "")
        weight_table = self._mysql_tables.get("weight_cache", "")
        runtime_table = self._mysql_tables.get("runtime_sync", "")
        req_table = self._mysql_tables.get("manual_requests", "")
        if not all([tasks_table, weight_table, runtime_table, req_table]):
            return False

        migrated = {"tasks": 0, "weights": 0, "runtime_sync": 0, "manual_requests": 0}
        try:
            # tasks
            rows = self._sqlite_fetchall_dicts(
                """
                SELECT id, root, task_key, task_type, entity_id, command_str, pid, timeout_sec,
                       attempts, manual_request_id, state, note, started_at, finished_at, rc
                FROM tasks
                ORDER BY id ASC
                """
            )
            if rows:
                self._mysql_exec_many(
                    f"""
                    INSERT INTO `{tasks_table}`(
                      host_name, root, task_key, task_type, entity_id, command_str, pid, timeout_sec,
                      attempts, manual_request_id, state, note, started_at, finished_at, rc
                    ) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON DUPLICATE KEY UPDATE
                      host_name=VALUES(host_name),
                      root=VALUES(root),
                      task_key=VALUES(task_key),
                      task_type=VALUES(task_type),
                      entity_id=VALUES(entity_id),
                      command_str=VALUES(command_str),
                      pid=VALUES(pid),
                      timeout_sec=VALUES(timeout_sec),
                      attempts=VALUES(attempts),
                      manual_request_id=VALUES(manual_request_id),
                      state=VALUES(state),
                      note=VALUES(note),
                      started_at=VALUES(started_at),
                      finished_at=VALUES(finished_at),
                      rc=VALUES(rc)
                    """,
                    [
                        (
                            self._node_id,
                            str(r["root"] or ""),
                            str(r["task_key"] or ""),
                            str(r["task_type"] or ""),
                            r["entity_id"],
                            str(r["command_str"] or ""),
                            int(r["pid"] or 0),
                            int(r["timeout_sec"] or 0),
                            int(r["attempts"] or 1),
                            r["manual_request_id"],
                            str(r["state"] or ""),
                            r.get("note"),
                            float(r["started_at"] or 0.0),
                            (float(r["finished_at"]) if r.get("finished_at") is not None else None),
                            r.get("rc"),
                        )
                        for r in rows
                    ],
                )
                migrated["tasks"] = len(rows)

            # weight_cache
            rows = self._sqlite_fetchall_dicts(
                "SELECT kind, root, entity_id, weight, computed_at FROM weight_cache"
            )
            if rows:
                self._mysql_exec_many(
                    f"""
                    INSERT INTO `{weight_table}`(host_name, kind, root, entity_id, weight, computed_at)
                    VALUES(%s,%s,%s,%s,%s,%s)
                    ON DUPLICATE KEY UPDATE
                      weight=VALUES(weight),
                      computed_at=VALUES(computed_at)
                    """,
                    [
                        (
                            self._node_id,
                            str(r["kind"] or ""),
                            str(r["root"] or ""),
                            int(r["entity_id"] or 0),
                            float(r["weight"] or 0.0),
                            float(r["computed_at"] or 0.0),
                        )
                        for r in rows
                    ],
                )
                migrated["weights"] = len(rows)

            # runtime_sync
            rows = self._sqlite_fetchall_dicts("SELECT key, payload_json, updated_at FROM runtime_sync")
            if rows:
                self._mysql_exec_many(
                    f"""
                    INSERT INTO `{runtime_table}`(host_name, `key`, payload_json, updated_at)
                    VALUES(%s,%s,%s,%s)
                    ON DUPLICATE KEY UPDATE
                      payload_json=VALUES(payload_json),
                      updated_at=VALUES(updated_at)
                    """,
                    [
                        (
                            self._node_id,
                            str(r["key"] or ""),
                            str(r["payload_json"] or "{}"),
                            float(r["updated_at"] or time.time()),
                        )
                        for r in rows
                    ],
                )
                migrated["runtime_sync"] = len(rows)

            # manual_requests
            rows = self._sqlite_fetchall_dicts(
                """
                SELECT id, root, task_type, entity_id, command_str, timeout_sec, status,
                       note, task_key, requested_at, launched_at, finished_at
                FROM manual_requests
                ORDER BY id ASC
                """
            )
            if rows:
                self._mysql_exec_many(
                    f"""
                    INSERT INTO `{req_table}`(
                      host_name, root, task_type, entity_id, command_str, timeout_sec, status,
                      note, task_key, requested_at, launched_at, finished_at
                    ) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON DUPLICATE KEY UPDATE
                      host_name=VALUES(host_name),
                      root=VALUES(root),
                      task_type=VALUES(task_type),
                      entity_id=VALUES(entity_id),
                      command_str=VALUES(command_str),
                      timeout_sec=VALUES(timeout_sec),
                      status=VALUES(status),
                      note=VALUES(note),
                      task_key=VALUES(task_key),
                      requested_at=VALUES(requested_at),
                      launched_at=VALUES(launched_at),
                      finished_at=VALUES(finished_at)
                    """,
                    [
                        (
                            self._node_id,
                            str(r["root"] or ""),
                            str(r["task_type"] or ""),
                            r["entity_id"],
                            str(r["command_str"] or ""),
                            int(r["timeout_sec"] or 0),
                            str(r["status"] or "pending"),
                            r.get("note"),
                            r.get("task_key"),
                            float(r["requested_at"] or 0.0),
                            (float(r["launched_at"]) if r.get("launched_at") is not None else None),
                            (float(r["finished_at"]) if r.get("finished_at") is not None else None),
                        )
                        for r in rows
                    ],
                )
                migrated["manual_requests"] = len(rows)

            self.conn.execute(
                """
                INSERT INTO runtime_sync(key, payload_json, updated_at)
                VALUES(?,?,?)
                ON CONFLICT(key) DO UPDATE SET payload_json=excluded.payload_json, updated_at=excluded.updated_at
                """,
                (
                    "taskstore_mysql_migrated_v1",
                    json.dumps(
                        {"status": "ok", "migrated": migrated, "at": int(time.time())},
                        ensure_ascii=False,
                    ),
                    time.time(),
                ),
            )
            self.conn.commit()
        except Exception as e:
            self.conn.execute(
                """
                INSERT INTO runtime_sync(key, payload_json, updated_at)
                VALUES(?,?,?)
                ON CONFLICT(key) DO UPDATE SET payload_json=excluded.payload_json, updated_at=excluded.updated_at
                """,
                (
                    "taskstore_mysql_migrated_v1",
                    json.dumps(
                        {"status": "error", "error": str(e), "at": int(time.time())},
                        ensure_ascii=False,
                    ),
                    time.time(),
                ),
            )
            self.conn.commit()
            return False
        return True

    @_task_store_serialized
    def mark_old_running_lost(self) -> None:
        now = time.time()
        if self._mysql_mode:
            tasks_table = self._mysql_tables.get("tasks", "")
            if tasks_table and self._mysql_available():
                try:
                    self._mysql_exec(
                        f"""
                        UPDATE `{tasks_table}`
                        SET state='lost', note=%s, finished_at=%s
                        WHERE host_name=%s AND state='running'
                        """,
                        ("daemon_restart", now, self._node_id),
                    )
                except Exception:
                    pass
        self.conn.execute(
            "UPDATE tasks SET state='lost', note='daemon_restart', finished_at=? WHERE state='running'",
            (now,),
        )
        self.conn.commit()

    @_task_store_serialized
    def add_running(self, task: RunningTask) -> int:
        if self._mysql_mode:
            tasks_table = self._mysql_tables.get("tasks", "")
            if tasks_table and self._mysql_available():
                try:
                    row_id, _ = self._mysql_exec(
                        f"""
                        INSERT INTO `{tasks_table}`(
                          host_name, root, task_key, task_type, entity_id, command_str, pid, timeout_sec, attempts, manual_request_id, state, started_at
                        ) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                        """,
                        (
                            self._node_id,
                            task.root,
                            task.task_key,
                            task.task_type,
                            task.entity_id,
                            task.command_str,
                            task.pid,
                            task.timeout_sec,
                            task.attempts,
                            task.manual_request_id,
                            "running",
                            task.started_at,
                        ),
                    )
                    # Minimal failover shadow (running rows only).
                    self.conn.execute(
                        """
                        INSERT OR REPLACE INTO tasks(
                          id, root, task_key, task_type, entity_id, command_str, pid, timeout_sec, attempts, manual_request_id, state, started_at
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            int(row_id),
                            task.root,
                            task.task_key,
                            task.task_type,
                            task.entity_id,
                            task.command_str,
                            task.pid,
                            task.timeout_sec,
                            task.attempts,
                            task.manual_request_id,
                            "running",
                            task.started_at,
                        ),
                    )
                    self.conn.commit()
                    return int(row_id)
                except Exception:
                    pass

        return super().add_running(task)

    @_task_store_serialized
    def finish(self, row_id: int, state: str, rc: int | None, note: str | None) -> None:
        now = time.time()
        if self._mysql_mode:
            tasks_table = self._mysql_tables.get("tasks", "")
            if tasks_table and self._mysql_available():
                try:
                    _, changed = self._mysql_exec(
                        f"""
                        UPDATE `{tasks_table}`
                        SET state=%s, rc=%s, note=%s, finished_at=%s
                        WHERE id=%s AND host_name=%s
                        """,
                        (state, rc, note, now, int(row_id), self._node_id),
                    )
                    if int(changed) > 0:
                        # Keep SQLite tiny in mysql mode: running failover only.
                        self.conn.execute("DELETE FROM tasks WHERE id=?", (int(row_id),))
                        self.conn.commit()
                        return
                except Exception:
                    pass

        super().finish(row_id, state, rc, note, finished_at=now)

    @_task_store_serialized
    def running_rows(self) -> list[dict[str, object]]:
        if self._mysql_mode:
            tasks_table = self._mysql_tables.get("tasks", "")
            if tasks_table and self._mysql_available():
                try:
                    return self._mysql_query(
                        f"SELECT * FROM `{tasks_table}` WHERE host_name=%s AND state='running' ORDER BY id ASC",
                        (self._node_id,),
                    )
                except Exception:
                    pass
        return super().running_rows()

    @_task_store_serialized
    def running_rows_for_root(self, root: str) -> list[dict[str, object]]:
        """Return running TaskStore rows for one root without a host-wide scan."""

        root_value = str(root or "").strip()
        if not root_value:
            return []
        if self._mysql_mode:
            tasks_table = self._mysql_tables.get("tasks", "")
            if tasks_table and self._mysql_available():
                try:
                    return self._mysql_query(
                        f"SELECT * FROM `{tasks_table}` "
                        "WHERE host_name=%s AND root=%s AND state='running' ORDER BY id ASC",
                        (self._node_id, root_value),
                    )
                except Exception:
                    pass
        return super().running_rows_for_root(root_value)

    @_task_store_serialized
    def running_count(self) -> int:
        if self._mysql_mode:
            tasks_table = self._mysql_tables.get("tasks", "")
            if tasks_table and self._mysql_available():
                try:
                    rows = self._mysql_query(
                        f"SELECT COUNT(*) AS cnt FROM `{tasks_table}` WHERE host_name=%s AND state='running'",
                        (self._node_id,),
                    )
                    return int((rows[0].get("cnt") if rows else 0) or 0)
                except Exception:
                    pass
        return super().running_count()

    @_task_store_serialized
    def running_task_summaries(self) -> list[dict[str, object]]:
        if self._mysql_mode:
            tasks_table = self._mysql_tables.get("tasks", "")
            if tasks_table and self._mysql_available():
                try:
                    return self._mysql_query(
                        f"""
                        SELECT id, root, task_type, entity_id, pid, command_str
                        FROM `{tasks_table}`
                        WHERE host_name=%s AND state='running'
                        ORDER BY id ASC
                        """,
                        (self._node_id,),
                    )
                except Exception:
                    pass
        return super().running_task_summaries()

    @_task_store_serialized
    def has_running_task_key(self, task_key: str) -> bool:
        if self._mysql_mode:
            tasks_table = self._mysql_tables.get("tasks", "")
            if tasks_table and self._mysql_available():
                try:
                    rows = self._mysql_query(
                        f"""
                        SELECT 1 AS present
                        FROM `{tasks_table}`
                        WHERE host_name=%s AND state='running' AND task_key=%s
                        LIMIT 1
                        """,
                        (self._node_id, str(task_key)),
                    )
                    return bool(rows)
                except Exception:
                    pass
        return super().has_running_task_key(task_key)

    @_task_store_serialized
    def last_task_started_at(self, task_key: str) -> float:
        if self._mysql_mode:
            tasks_table = self._mysql_tables.get("tasks", "")
            if tasks_table and self._mysql_available():
                try:
                    rows = self._mysql_query(
                        f"""
                        SELECT MAX(started_at) AS started_at
                        FROM `{tasks_table}`
                        WHERE host_name=%s AND task_key=%s
                        """,
                        (self._node_id, str(task_key)),
                    )
                    return float((rows[0].get("started_at") if rows else 0.0) or 0.0)
                except Exception:
                    pass
        return super().last_task_started_at(task_key)

    @_task_store_serialized
    def recent_task_problem_counts(
        self,
        *,
        root: str,
        task_type: str,
        since_sec: int,
        states: tuple[str, ...] = ("failed", "timeout", "lost"),
    ) -> dict[int, int]:
        cutoff = time.time() - float(max(60, int(since_sec)))
        wanted_states = tuple(str(s or "").strip().lower() for s in states if str(s or "").strip())
        if not wanted_states:
            return {}

        out: dict[int, int] = {}
        if self._mysql_mode:
            tasks_table = self._mysql_tables.get("tasks", "")
            if tasks_table and self._mysql_available():
                try:
                    placeholders = ",".join(["%s"] * len(wanted_states))
                    rows = self._mysql_query(
                        f"""
                        SELECT entity_id, COUNT(*) AS cnt
                        FROM `{tasks_table}`
                        WHERE host_name=%s
                          AND root=%s
                          AND task_type=%s
                          AND entity_id IS NOT NULL
                          AND state IN ({placeholders})
                          AND COALESCE(finished_at, started_at) >= %s
                        GROUP BY entity_id
                        """,
                        (self._node_id, str(root), str(task_type), *wanted_states, cutoff),
                    )
                    for row in rows:
                        try:
                            eid = int(row.get("entity_id") or 0)
                            cnt = int(row.get("cnt") or 0)
                        except Exception:
                            continue
                        if eid > 0 and cnt > 0:
                            out[eid] = cnt
                    return out
                except Exception:
                    pass

        placeholders = ",".join(["?"] * len(wanted_states))
        rows = self._sqlite_fetchall_dicts(
            f"""
            SELECT entity_id, COUNT(*) AS cnt
            FROM tasks
            WHERE root=?
              AND task_type=?
              AND entity_id IS NOT NULL
              AND state IN ({placeholders})
              AND COALESCE(finished_at, started_at) >= ?
            GROUP BY entity_id
            """,
            (str(root), str(task_type), *wanted_states, cutoff),
        )
        for row in rows:
            try:
                eid = int(row.get("entity_id") or 0)
                cnt = int(row.get("cnt") or 0)
            except Exception:
                continue
            if eid > 0 and cnt > 0:
                out[eid] = cnt
        return out

    @_task_store_serialized
    def recent_task_duration_stats(
        self,
        *,
        root: str,
        task_type: str,
        since_sec: int,
        min_duration_sec: int = 0,
    ) -> dict[int, dict[str, object]]:
        cutoff = time.time() - float(max(60, int(since_sec)))
        min_duration = max(0.0, float(min_duration_sec or 0))
        if self._mysql_mode:
            tasks_table = self._mysql_tables.get("tasks", "")
            if tasks_table and self._mysql_available():
                try:
                    rows = self._mysql_query(
                        f"""
                        SELECT entity_id, started_at, finished_at
                        FROM `{tasks_table}`
                        WHERE host_name=%s
                          AND root=%s
                          AND task_type=%s
                          AND entity_id IS NOT NULL
                          AND state='done'
                          AND COALESCE(rc, 0)=0
                          AND started_at IS NOT NULL
                          AND finished_at IS NOT NULL
                          AND finished_at >= %s
                        ORDER BY finished_at ASC
                        """,
                        (self._node_id, str(root), str(task_type), cutoff),
                    )
                    return self._aggregate_task_duration_rows(rows, min_duration=min_duration)
                except Exception:
                    pass

        rows = self._sqlite_fetchall_dicts(
            """
            SELECT entity_id, started_at, finished_at
            FROM tasks
            WHERE root=?
              AND task_type=?
              AND entity_id IS NOT NULL
              AND state='done'
              AND COALESCE(rc, 0)=0
              AND started_at IS NOT NULL
              AND finished_at IS NOT NULL
              AND finished_at >= ?
            ORDER BY finished_at ASC
            """,
            (str(root), str(task_type), cutoff),
        )
        return self._aggregate_task_duration_rows(rows, min_duration=min_duration)

    @staticmethod
    def _aggregate_task_duration_rows(
        rows: list[dict[str, object]],
        *,
        min_duration: float,
    ) -> dict[int, dict[str, object]]:
        out: dict[int, dict[str, object]] = {}
        for row in rows:
            try:
                eid = int(row.get("entity_id") or 0)
                started = float(row.get("started_at") or 0.0)
                finished = float(row.get("finished_at") or 0.0)
            except Exception:
                continue
            if eid <= 0 or started <= 0 or finished <= 0:
                continue
            duration = max(0.0, finished - started)
            if duration < min_duration:
                continue
            stats = out.setdefault(
                eid,
                {
                    "success_count": 0,
                    "max_duration_sec": 0.0,
                    "last_duration_sec": 0.0,
                    "last_finished_at": 0.0,
                },
            )
            stats["success_count"] = int(stats.get("success_count") or 0) + 1
            stats["max_duration_sec"] = max(float(stats.get("max_duration_sec") or 0.0), duration)
            if finished >= float(stats.get("last_finished_at") or 0.0):
                stats["last_duration_sec"] = duration
                stats["last_finished_at"] = finished
        return out

    @_task_store_serialized
    def get_weights(self, kind: str, root: str, max_age_sec: int) -> dict[int, float]:
        min_ts = time.time() - max(1, max_age_sec)
        out: dict[int, float] = {}
        if self._mysql_mode:
            table = self._mysql_tables.get("weight_cache", "")
            if table and self._mysql_available():
                try:
                    rows = self._mysql_query(
                        f"""
                        SELECT entity_id, weight
                        FROM `{table}`
                        WHERE host_name=%s AND kind=%s AND root=%s AND computed_at>=%s
                        """,
                        (self._node_id, kind, root, min_ts),
                    )
                    for row in rows:
                        out[int(row["entity_id"])] = float(row["weight"])
                    return out
                except Exception:
                    pass

        cur = self.conn.execute(
            "SELECT entity_id, weight FROM weight_cache WHERE kind=? AND root=? AND computed_at>=?",
            (kind, root, min_ts),
        )
        for row in cur.fetchall():
            out[int(row["entity_id"])] = float(row["weight"])
        return out

    @_task_store_serialized
    def put_weights(self, kind: str, root: str, weights: dict[int, float]) -> None:
        now = time.time()
        if self._mysql_mode:
            table = self._mysql_tables.get("weight_cache", "")
            if table and self._mysql_available():
                try:
                    self._mysql_exec(
                        f"DELETE FROM `{table}` WHERE host_name=%s AND kind=%s AND root=%s",
                        (self._node_id, kind, root),
                    )
                    params = [(self._node_id, kind, root, int(eid), float(w), now) for eid, w in weights.items()]
                    if params:
                        self._mysql_exec_many(
                            f"""
                            INSERT INTO `{table}`(host_name, kind, root, entity_id, weight, computed_at)
                            VALUES(%s,%s,%s,%s,%s,%s)
                            """,
                            params,
                        )
                    # Not required in mysql mode; keep sqlite cache small.
                    self.conn.execute("DELETE FROM weight_cache WHERE kind=? AND root=?", (kind, root))
                    self.conn.commit()
                    return
                except Exception:
                    pass

        self.conn.execute("DELETE FROM weight_cache WHERE kind=? AND root=?", (kind, root))
        self.conn.executemany(
            "INSERT INTO weight_cache(kind, root, entity_id, weight, computed_at) VALUES(?,?,?,?,?)",
            [(kind, root, int(eid), float(w), now) for eid, w in weights.items()],
        )
        self.conn.commit()

    @_task_store_serialized
    def compact_tasks(
        self,
        *,
        now_ts: float,
        keep_days: int,
        max_rows: int,
        run_vacuum: bool,
        archive_enabled: bool = True,
        archive_dir: str = "/opt/mcd/var/task-history",
        archive_keep_days: int = 14,
    ) -> tuple[int, int, bool]:
        """Compact historical task rows (non-running only).

        Returns: (deleted_rows, remaining_non_running_rows, vacuum_done)
        """
        deleted_rows = 0
        keep_days = max(0, int(keep_days))
        max_rows = max(0, int(max_rows))
        archive_keep_days = max(1, int(archive_keep_days))

        def _prune_task_archives() -> None:
            if not archive_enabled:
                return
            base = Path(archive_dir)
            if not base.exists():
                return
            cutoff = float(now_ts) - (float(archive_keep_days) * 86400.0)
            for item in base.glob("tasks-*.jsonl.gz"):
                try:
                    if item.stat().st_mtime < cutoff:
                        item.unlink()
                except Exception:
                    continue

        def _archive_rows(rows_iter: object) -> int:
            if not archive_enabled:
                return 0
            try:
                base = Path(archive_dir)
                base.mkdir(parents=True, exist_ok=True)
                stamp = datetime.fromtimestamp(float(now_ts), tz=timezone.utc).strftime("%Y%m%d-%H%M%S")
                target = base / f"tasks-{stamp}.jsonl.gz"
                written = 0
                with gzip.open(target, "at", encoding="utf-8") as fh:
                    for row in rows_iter:  # type: ignore[union-attr]
                        fh.write(json.dumps(dict(row), ensure_ascii=False, sort_keys=True) + "\n")
                        written += 1
                if written == 0:
                    try:
                        target.unlink()
                    except Exception:
                        pass
                return written
            except Exception as e:
                logging.warning("tasks archive failed: %s", e)
                return 0

        def _archive_sqlite_rows(where_sql: str, params: tuple[object, ...]) -> int:
            if not archive_enabled:
                return 0
            rows = self.conn.execute(
                f"""
                SELECT id, root, task_key, task_type, entity_id, command_str,
                       pid, timeout_sec, attempts, state, note, started_at,
                       finished_at, rc, manual_request_id
                FROM tasks
                WHERE {where_sql}
                ORDER BY COALESCE(finished_at, started_at) ASC, id ASC
                """,
                params,
            )
            return _archive_rows(rows)

        def _archive_mysql_rows(tasks_table: str, where_sql: str, params: tuple[object, ...]) -> int:
            if not archive_enabled or not tasks_table:
                return 0
            try:
                rows = self._mysql_query(
                    f"""
                    SELECT id, host_name, root, task_key, task_type, entity_id,
                           command_str, pid, timeout_sec, attempts, state, note,
                           started_at, finished_at, rc, manual_request_id
                    FROM `{tasks_table}`
                    WHERE host_name=%s AND {where_sql}
                    ORDER BY COALESCE(finished_at, started_at) ASC, id ASC
                    """,
                    (self._node_id, *params),
                )
                return _archive_rows(rows)
            except Exception as e:
                logging.warning("tasks mysql archive failed: %s", e)
                return 0

        if self._mysql_mode:
            tasks_table = self._mysql_tables.get("tasks", "")
            if tasks_table and self._mysql_available():
                try:
                    if keep_days > 0:
                        cutoff = float(now_ts) - (float(keep_days) * 86400.0)
                        _archive_mysql_rows(
                            tasks_table,
                            "state!='running' AND COALESCE(finished_at, started_at) < %s",
                            (cutoff,),
                        )
                        _, cnt = self._mysql_exec(
                            f"""
                            DELETE FROM `{tasks_table}`
                            WHERE host_name=%s AND state!='running' AND COALESCE(finished_at, started_at) < %s
                            """,
                            (self._node_id, cutoff),
                        )
                        deleted_rows += int(cnt)

                    rows = self._mysql_query(
                        f"SELECT COUNT(*) AS cnt FROM `{tasks_table}` WHERE host_name=%s AND state!='running'",
                        (self._node_id,),
                    )
                    non_running = int((rows[0].get("cnt") if rows else 0) or 0)
                    if max_rows > 0 and non_running > max_rows:
                        overflow = non_running - max_rows
                        _archive_mysql_rows(
                            tasks_table,
                            """
                            id IN (
                              SELECT id FROM (
                                SELECT id
                                FROM `{tasks_table}`
                                WHERE host_name=%s AND state!='running'
                                ORDER BY COALESCE(finished_at, started_at) ASC, id ASC
                                LIMIT %s
                              ) t
                            )
                            """.replace("{tasks_table}", tasks_table),
                            (self._node_id, overflow),
                        )
                        _, cnt = self._mysql_exec(
                            f"""
                            DELETE FROM `{tasks_table}`
                            WHERE id IN (
                              SELECT id FROM (
                                SELECT id
                                FROM `{tasks_table}`
                                WHERE host_name=%s AND state!='running'
                                ORDER BY COALESCE(finished_at, started_at) ASC, id ASC
                                LIMIT %s
                              ) t
                            )
                            """,
                            (self._node_id, overflow),
                        )
                        deleted_rows += int(cnt)
                        rows = self._mysql_query(
                            f"SELECT COUNT(*) AS cnt FROM `{tasks_table}` WHERE host_name=%s AND state!='running'",
                            (self._node_id,),
                        )
                        non_running = int((rows[0].get("cnt") if rows else 0) or 0)

                    # Keep sqlite fallback minimal (running only) in mysql mode.
                    _archive_sqlite_rows("state!='running'", ())
                    self.conn.execute("DELETE FROM tasks WHERE state!='running'")
                    self.conn.commit()
                    _prune_task_archives()
                    return deleted_rows, non_running, False
                except Exception:
                    pass

        if keep_days > 0:
            cutoff = float(now_ts) - (float(keep_days) * 86400.0)
            _archive_sqlite_rows("state!='running' AND COALESCE(finished_at, started_at) < ?", (cutoff,))
            cur = self.conn.execute(
                "DELETE FROM tasks WHERE state!='running' AND COALESCE(finished_at, started_at) < ?",
                (cutoff,),
            )
            deleted_rows += int(cur.rowcount or 0)

        row = self.conn.execute("SELECT COUNT(*) AS cnt FROM tasks WHERE state!='running'").fetchone()
        non_running = int(row["cnt"] if row else 0)
        if max_rows > 0 and non_running > max_rows:
            overflow = non_running - max_rows
            _archive_sqlite_rows(
                """
                id IN (
                  SELECT id
                  FROM tasks
                  WHERE state!='running'
                  ORDER BY COALESCE(finished_at, started_at) ASC, id ASC
                  LIMIT ?
                )
                """,
                (overflow,),
            )
            cur = self.conn.execute(
                """
                DELETE FROM tasks
                WHERE id IN (
                  SELECT id
                  FROM tasks
                  WHERE state!='running'
                  ORDER BY COALESCE(finished_at, started_at) ASC, id ASC
                  LIMIT ?
                )
                """,
                (overflow,),
            )
            deleted_rows += int(cur.rowcount or 0)
            row = self.conn.execute("SELECT COUNT(*) AS cnt FROM tasks WHERE state!='running'").fetchone()
            non_running = int(row["cnt"] if row else 0)

        self.conn.commit()

        vacuum_done = False
        if run_vacuum and deleted_rows > 0:
            self.conn.execute("VACUUM")
            vacuum_done = True

        _prune_task_archives()

        return deleted_rows, non_running, vacuum_done

    @_task_store_serialized
    def task_lifecycle(
        self,
        *,
        now_ts: float,
        min_age_sec: int,
        archive_dir: str,
        admission_dir: str,
        dry_run: bool,
        states: tuple[str, ...] = ("done", "failed", "timeout", "lost", "skipped", "cancelled"),
    ) -> dict[str, object]:
        """Preview/apply safe archival of old terminal task receipts.

        Running rows and rows whose execution lock is currently held are
        preserved.  The lock directory contains persistent inode names, so
        existence alone is not treated as activity; POSIX flock probing keeps
        stale lock files from blocking cleanup forever and fails closed when a
        lock cannot be inspected.
        """

        wanted_states = tuple(
            dict.fromkeys(str(state or "").strip().lower() for state in states if str(state or "").strip())
        )
        if not wanted_states:
            wanted_states = ("done", "failed", "timeout", "lost", "skipped", "cancelled")
        now = float(now_ts)
        cutoff = now - max(0.0, float(min_age_sec))
        running_rows = self.running_rows()
        running_ids = sorted(int(row.get("id") or 0) for row in running_rows if int(row.get("id") or 0) > 0)

        def _fetch_rows() -> list[dict[str, object]]:
            placeholders = ",".join(["%s"] * len(wanted_states))
            if self._mysql_mode:
                table = self._mysql_tables.get("tasks", "")
                if table and self._mysql_available():
                    try:
                        return self._mysql_query(
                            f"""
                            SELECT id, host_name, root, task_key, task_type, entity_id,
                                   command_str, pid, timeout_sec, attempts, state, note,
                                   started_at, finished_at, rc, manual_request_id
                            FROM `{table}`
                            WHERE host_name=%s
                              AND state IN ({placeholders})
                              AND COALESCE(finished_at, started_at) < %s
                            ORDER BY COALESCE(finished_at, started_at) ASC, id ASC
                            """,
                            (self._node_id, *wanted_states, cutoff),
                        )
                    except Exception:
                        pass
            sqlite_placeholders = ",".join(["?"] * len(wanted_states))
            return self._sqlite_fetchall_dicts(
                f"""
                SELECT id, root, task_key, task_type, entity_id, command_str,
                       pid, timeout_sec, attempts, state, note, started_at,
                       finished_at, rc, manual_request_id
                FROM tasks
                WHERE state IN ({sqlite_placeholders})
                  AND COALESCE(finished_at, started_at) < ?
                ORDER BY COALESCE(finished_at, started_at) ASC, id ASC
                """,
                (*wanted_states, cutoff),
            )

        def _lock_held(task_key: str) -> bool:
            digest = hashlib.sha256(str(task_key).encode("utf-8")).hexdigest()
            path = Path(admission_dir) / f"{digest}.lock"
            if not path.exists():
                return False
            if fcntl is None:
                return True
            try:
                with path.open("a+") as handle:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                return False
            except BlockingIOError:
                return True
            except OSError:
                return True

        rows = _fetch_rows()
        protected_rows: list[dict[str, object]] = []
        candidate_rows: list[dict[str, object]] = []
        for row in rows:
            if _lock_held(str(row.get("task_key") or "")):
                protected_rows.append(row)
            else:
                candidate_rows.append(row)

        candidate_ids = [int(row.get("id") or 0) for row in candidate_rows if int(row.get("id") or 0) > 0]
        protected_ids = [int(row.get("id") or 0) for row in protected_rows if int(row.get("id") or 0) > 0]
        dead_letter_states = {"failed", "timeout", "lost"}
        dead_letter_ids = [
            int(row.get("id") or 0)
            for row in candidate_rows
            if int(row.get("id") or 0) > 0 and str(row.get("state") or "").strip().lower() in dead_letter_states
        ]
        preserved_by_state: dict[str, list[int]] = {"running": list(running_ids)}
        for row in protected_rows:
            state = str(row.get("state") or "unknown").strip().lower() or "unknown"
            preserved_by_state.setdefault(state, []).append(int(row.get("id") or 0))

        result: dict[str, object] = {
            "phase": "dry_run" if dry_run else "apply",
            "cutoff_ts": cutoff,
            "candidate_ids": candidate_ids,
            "deleted_ids": [],
            "protected_ids": protected_ids,
            "dead_letter_ids": dead_letter_ids,
            "running_ids": running_ids,
            "preserved_by_state": preserved_by_state,
            "archive_path": "",
            "admission_dir": str(admission_dir),
        }
        if dry_run or not candidate_rows:
            return result

        archive_root = Path(archive_dir)
        archive_root.mkdir(parents=True, exist_ok=True)
        archive_path = archive_root / f"tasks-lifecycle-{time.time_ns()}.jsonl.gz"
        try:
            with gzip.open(archive_path, "wt", encoding="utf-8") as handle:
                for row in candidate_rows:
                    handle.write(json.dumps(dict(row), ensure_ascii=False, sort_keys=True) + "\n")
        except Exception:
            archive_path.unlink(missing_ok=True)
            raise

        deleted_ids: list[int] = []
        if self._mysql_mode:
            table = self._mysql_tables.get("tasks", "")
            if table and self._mysql_available():
                try:
                    placeholders = ",".join(["%s"] * len(candidate_ids))
                    self._mysql_exec(
                        f"DELETE FROM `{table}` WHERE host_name=%s AND id IN ({placeholders})",
                        (self._node_id, *candidate_ids),
                    )
                    deleted_ids = list(candidate_ids)
                except Exception:
                    deleted_ids = []
        if not deleted_ids:
            placeholders = ",".join(["?"] * len(candidate_ids))
            self.conn.execute(f"DELETE FROM tasks WHERE id IN ({placeholders})", tuple(candidate_ids))
            self.conn.commit()
            deleted_ids = list(candidate_ids)
        result["phase"] = "applied"
        result["deleted_ids"] = deleted_ids
        result["archive_path"] = str(archive_path)
        return result

    @_task_store_serialized
    def purge_failed_tasks(
        self,
        *,
        admission_dir: str,
        dry_run: bool,
        expected_candidate_ids: list[object] | None = None,
    ) -> dict[str, object]:
        """Compatibility operation for explicitly purging failure receipts."""

        archive_dir = str(getattr(self.cfg, "tasks_archive_dir", "/opt/mcd/var/task-history"))
        preview = self.task_lifecycle(
            now_ts=time.time(),
            min_age_sec=0,
            archive_dir=archive_dir,
            admission_dir=admission_dir,
            dry_run=True,
            states=("failed", "timeout", "lost"),
        )
        if dry_run:
            return preview
        actual = sorted(int(value) for value in preview.get("candidate_ids", []) if int(value) > 0)
        expected = sorted(
            int(value) for value in (expected_candidate_ids or []) if str(value).strip().isdigit() and int(value) > 0
        )
        if expected_candidate_ids is not None and expected != actual:
            preview["phase"] = "preflight_changed"
            preview["reason"] = "candidate_ids_changed"
            return preview
        return self.task_lifecycle(
            now_ts=time.time(),
            min_age_sec=0,
            archive_dir=archive_dir,
            admission_dir=admission_dir,
            dry_run=False,
            states=("failed", "timeout", "lost"),
        )

    @_task_store_serialized
    def put_runtime_sync(self, key: str, payload: dict[str, object]) -> None:
        now = time.time()
        if self._mysql_mode:
            table = self._mysql_tables.get("runtime_sync", "")
            if table and self._mysql_available():
                try:
                    self._mysql_exec(
                        f"""
                        INSERT INTO `{table}`(host_name, `key`, payload_json, updated_at)
                        VALUES(%s,%s,%s,%s)
                        ON DUPLICATE KEY UPDATE payload_json=VALUES(payload_json), updated_at=VALUES(updated_at)
                        """,
                        (self._node_id, str(key), json.dumps(payload, ensure_ascii=False), now),
                    )
                except Exception:
                    pass
        super().put_runtime_sync(key, payload, updated_at=now)

    @_task_store_serialized
    def get_runtime_sync(self, key: str) -> dict[str, object] | None:
        if self._mysql_mode:
            table = self._mysql_tables.get("runtime_sync", "")
            if table and self._mysql_available():
                try:
                    rows = self._mysql_query(
                        f"SELECT payload_json FROM `{table}` WHERE host_name=%s AND `key`=%s LIMIT 1",
                        (self._node_id, str(key)),
                    )
                    if rows:
                        raw = str(rows[0].get("payload_json") or "").strip()
                        if raw:
                            payload = json.loads(raw)
                            if isinstance(payload, dict):
                                return payload
                except Exception:
                    pass
        return super().get_runtime_sync(key)

    @_task_store_serialized
    def delete_runtime_sync(self, keys: list[str]) -> int:
        clean = list(dict.fromkeys(str(key or "").strip() for key in keys if str(key or "").strip()))
        if not clean:
            return 0
        if self._mysql_mode:
            table = self._mysql_tables.get("runtime_sync", "")
            if table and self._mysql_available():
                try:
                    placeholders = ",".join(["%s"] * len(clean))
                    self._mysql_exec(
                        f"DELETE FROM `{table}` WHERE host_name=%s AND `key` IN ({placeholders})",
                        (self._node_id, *clean),
                    )
                except Exception:
                    pass
        placeholders = ",".join(["?"] * len(clean))
        cur = self.conn.execute(
            f"DELETE FROM runtime_sync WHERE key IN ({placeholders})",
            tuple(clean),
        )
        self.conn.commit()
        return int(cur.rowcount or 0)

    @_task_store_serialized
    def list_runtime_sync(self, prefix: str = "") -> list[tuple[str, dict[str, object]]]:
        key_prefix = str(prefix or "")
        out: dict[str, dict[str, object]] = {}

        def _add_rows(rows: list[dict[str, object]] | list[sqlite3.Row]) -> None:
            for row in rows:
                try:
                    key = str(row["key"] or "")
                    raw = str(row["payload_json"] or "").strip()
                except Exception:
                    continue
                if not key or not raw:
                    continue
                try:
                    payload = json.loads(raw)
                except Exception:
                    continue
                if isinstance(payload, dict):
                    out[key] = payload

        if self._mysql_mode:
            table = self._mysql_tables.get("runtime_sync", "")
            if table and self._mysql_available():
                try:
                    if key_prefix:
                        rows = self._mysql_query(
                            f"SELECT `key`, payload_json FROM `{table}` WHERE host_name=%s AND `key` LIKE %s",
                            (self._node_id, f"{key_prefix}%"),
                        )
                    else:
                        rows = self._mysql_query(
                            f"SELECT `key`, payload_json FROM `{table}` WHERE host_name=%s",
                            (self._node_id,),
                        )
                    _add_rows(rows)
                except Exception:
                    pass

        try:
            if key_prefix:
                rows = self.conn.execute(
                    "SELECT key, payload_json FROM runtime_sync WHERE key LIKE ?",
                    (f"{key_prefix}%",),
                ).fetchall()
            else:
                rows = self.conn.execute("SELECT key, payload_json FROM runtime_sync").fetchall()
            _add_rows(rows)
        except Exception:
            pass

        return sorted(out.items())

    @_task_store_serialized
    def enqueue_bound_request(
        self, *, root: str, task_type: str, entity_id: int | None, command_str: str,
        timeout_sec: int, subject_id: str, request_key: str, requested_at: float | None = None,
    ) -> int:
        request = dict(root=root, task_type=task_type, entity_id=entity_id, command_str=command_str,
                       timeout_sec=timeout_sec, subject_id=subject_id, request_key=request_key, requested_at=requested_at)
        if sqlite_lifecycle.read_bound(self.conn, request_key) is not None or not self._mysql_mode:
            return super().enqueue_bound_request(**request)
        if not self._mysql_available():
            raise OSError("manual_request_store_unavailable")

        connection = self._mysql_conn
        assert connection is not None
        records = self._mysql_tables["runtime_sync"]
        requests = self._mysql_tables["manual_requests"]
        key = _bound_request_record(request_key)
        fingerprint = hashlib.sha256(json.dumps(request | {"requested_at": None}, sort_keys=True).encode()).hexdigest()
        now = time.time() if requested_at is None else requested_at
        try:
            connection.begin()
            with connection.cursor() as cursor:
                # Use the scheduler's existing per-host state to claim the replay key.
                # The binding and the ordinary manual queue row commit together.
                cursor.execute(
                    f"INSERT INTO `{records}`(host_name,`key`,payload_json,updated_at) VALUES(%s,%s,%s,%s) "
                    "ON DUPLICATE KEY UPDATE `key`=VALUES(`key`)",
                    (self._node_id, key, "{}", now),
                )
                cursor.execute(
                    f"SELECT payload_json FROM `{records}` WHERE host_name=%s AND `key`=%s FOR UPDATE",
                    (self._node_id, key),
                )
                binding = json.loads(cursor.fetchone()["payload_json"])
                if binding:
                    if binding.get("fingerprint") != fingerprint:
                        raise ValueError("manual_request_binding_mismatch")
                    request_id = int(binding["id"])
                else:
                    cursor.execute(
                        f"INSERT INTO `{requests}`(host_name,root,task_type,entity_id,command_str,"
                        "timeout_sec,status,requested_at,note) VALUES(%s,%s,%s,%s,%s,%s,'pending',%s,%s)",
                        (self._node_id, root, task_type, entity_id, command_str, timeout_sec, now,
                         _BOUND_INSTANCE_NOTE + subject_id),
                    )
                    request_id = int(cursor.lastrowid)
                    cursor.execute(
                        f"UPDATE `{records}` SET payload_json=%s WHERE host_name=%s AND `key`=%s",
                        (json.dumps({"id": request_id, "fingerprint": fingerprint}), self._node_id, key),
                    )
            connection.commit()
        except ValueError:
            try:
                connection.rollback()
            except MySQLError:
                self._mysql_mark_error()
            raise
        except (MySQLError, OSError) as exc:
            self._mysql_mark_error()
            raise OSError("manual_request_store_unavailable") from exc
        return request_id

    @_task_store_serialized
    def read_bound_request(self, request_key: str) -> dict[str, object] | None:
        local = sqlite_lifecycle.read_bound(self.conn, request_key)
        if local is not None or not self._mysql_available():
            return local
        records = self._mysql_tables["runtime_sync"]
        requests = self._mysql_tables["manual_requests"]
        placeholders, aliases = self._mysql_alias_where()
        try:
            rows = self._mysql_query(
                "SELECT r.id,r.task_type,r.entity_id,r.status,r.launched_at,r.finished_at,r.note "
                f"FROM `{records}` AS b JOIN `{requests}` AS r "
                "ON r.host_name=b.host_name AND r.id=CAST(JSON_UNQUOTE(JSON_EXTRACT(b.payload_json,'$.id')) AS UNSIGNED) "
                f"WHERE b.host_name IN ({placeholders}) AND b.`key`=%s",
                (*aliases, _bound_request_record(request_key)),
            )
        except (MySQLError, OSError, RuntimeError):
            return None
        return rows[0] if len(rows) == 1 else None

    @_task_store_serialized
    def enqueue_manual_request(
        self,
        *,
        root: str,
        task_type: str,
        entity_id: int | None,
        command_str: str,
        timeout_sec: int,
        target_host_name: str | None = None,
        request_key: str | None = None,
        request_instance_uid: str | None = None,
        reuse_existing: bool = False,
    ) -> int:
        now = time.time()
        if request_key is not None:
            if (target_host_name is not None and not self._is_local_host_alias(target_host_name)) or not request_instance_uid:
                raise ValueError("manual_request_binding_unsupported")
            return self.enqueue_bound_request(
                root=root, task_type=task_type, entity_id=entity_id,
                command_str=command_str, timeout_sec=timeout_sec, subject_id=request_instance_uid,
                request_key=request_key, requested_at=now,
            )
        target_host = str(target_host_name or self._node_id).strip() or self._node_id
        if self._mysql_mode:
            table = self._mysql_tables.get("manual_requests", "")
            if table and self._mysql_available():
                try:
                    if reuse_existing:
                        requests = self._mysql_query(
                            f"SELECT id FROM `{table}` WHERE host_name=%s AND root=%s "
                            "AND task_type=%s AND command_str=%s ORDER BY id LIMIT 1",
                            (target_host, root, task_type, command_str),
                        )
                        if requests:
                            return int(requests[0]["id"])
                    req_id, _ = self._mysql_exec(
                        f"""
                        INSERT INTO `{table}`(
                          host_name, root, task_type, entity_id, command_str, timeout_sec, status, requested_at
                        ) VALUES(%s,%s,%s,%s,%s,%s,'pending',%s)
                        """,
                        (target_host, str(root), str(task_type), entity_id, str(command_str), int(timeout_sec), now),
                    )
                    if self._is_local_host_alias(target_host):
                        self.conn.execute(
                            """
                            INSERT OR REPLACE INTO manual_requests(
                              id, root, task_type, entity_id, command_str, timeout_sec, status, requested_at
                            ) VALUES(?,?,?,?,?,?,?,?)
                            """,
                            (
                                int(req_id),
                                str(root),
                                str(task_type),
                                entity_id,
                                str(command_str),
                                int(timeout_sec),
                                "pending",
                                now,
                            ),
                        )
                        self.conn.commit()
                    return int(req_id)
                except Exception:
                    pass

        if reuse_existing:
            existing = self.conn.execute(
                "SELECT id FROM manual_requests WHERE root=? AND task_type=? AND command_str=? ORDER BY id LIMIT 1",
                (root, task_type, command_str),
            ).fetchone()
            if existing is not None:
                return int(existing["id"])
        cur = self.conn.execute(
            """
            INSERT INTO manual_requests(
              root, task_type, entity_id, command_str, timeout_sec, status, requested_at
            ) VALUES(?,?,?,?,?,'pending',?)
            """,
            (
                str(root),
                str(task_type),
                entity_id,
                str(command_str),
                int(timeout_sec),
                now,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    @_task_store_serialized
    def pending_manual_requests(
        self, root: str | None, limit: int = 32, *,
        task_type: str | None = None, exclude_task_type: str | None = None,
    ) -> list[dict[str, object]]:
        lim = max(1, int(limit))
        if self._mysql_mode:
            table = self._mysql_tables.get("manual_requests", "")
            if table and self._mysql_available():
                try:
                    placeholders, aliases = self._mysql_alias_where()
                    clauses = [f"host_name IN ({placeholders})", "status='pending'"]
                    params = list(aliases)
                    if root is not None:
                        clauses.append("root=%s")
                        params.append(str(root))
                    if task_type is not None:
                        clauses.append("task_type=%s")
                        params.append(task_type)
                    if exclude_task_type is not None:
                        clauses.append("task_type<>%s")
                        params.append(exclude_task_type)
                    rows = self._mysql_query(
                        f"SELECT * FROM `{table}` WHERE {' AND '.join(clauses)} "
                        f"ORDER BY requested_at ASC, id ASC LIMIT {lim}",
                        tuple(params),
                    )
                    for row in rows:
                        note = str(row.get("note") or "")
                        if note.startswith(_BOUND_INSTANCE_NOTE):
                            row["request_instance_uid"] = note.removeprefix(_BOUND_INSTANCE_NOTE)
                    return rows
                except Exception:
                    pass

        return super().pending_manual_requests(
            root, lim, task_type=task_type, exclude_task_type=exclude_task_type,
        )

    @_task_store_serialized
    def get_manual_request_status(self, req_id: int) -> str | None:
        return self.get_manual_request_status_for_host(req_id, None)

    @_task_store_serialized
    def get_manual_request_status_for_host(self, req_id: int, host_name: str | None = None) -> str | None:
        target_host = str(host_name or self._node_id).strip() or self._node_id
        if self._mysql_mode:
            table = self._mysql_tables.get("manual_requests", "")
            if table and self._mysql_available():
                try:
                    if host_name is None:
                        placeholders, aliases = self._mysql_alias_where()
                        rows = self._mysql_query(
                            f"SELECT status FROM `{table}` WHERE id=%s AND host_name IN ({placeholders}) LIMIT 1",
                            (int(req_id), *aliases),
                        )
                    else:
                        rows = self._mysql_query(
                            f"SELECT status FROM `{table}` WHERE id=%s AND host_name=%s LIMIT 1",
                            (int(req_id), target_host),
                        )
                    if rows:
                        return str(rows[0].get("status") or "")
                except Exception:
                    pass
        return super().get_manual_request_status(req_id)

    @_task_store_serialized
    def cancel_manual_request(self, req_id: int, note: str = "fallback_direct_exec") -> bool:
        now = time.time()
        if self._mysql_mode:
            table = self._mysql_tables.get("manual_requests", "")
            if table and self._mysql_available():
                try:
                    placeholders, aliases = self._mysql_alias_where()
                    _, cnt = self._mysql_exec(
                        f"""
                        UPDATE `{table}`
                        SET status='cancelled', note=%s, finished_at=%s
                        WHERE id=%s AND host_name IN ({placeholders}) AND status='pending'
                        """,
                        (str(note), now, int(req_id), *aliases),
                    )
                    self.conn.execute(
                        """
                        UPDATE manual_requests
                        SET status='cancelled', note=?, finished_at=?
                        WHERE id=? AND request_key IS NULL AND status='pending'
                        """,
                        (str(note), now, int(req_id)),
                    )
                    self.conn.commit()
                    return int(cnt) > 0
                except Exception:
                    pass

        return super().cancel_manual_request(req_id, note, finished_at=now)

    @_task_store_serialized
    def mark_manual_request_launched(self, req_id: int, task_key: str) -> None:
        now = time.time()
        if self._mysql_mode:
            table = self._mysql_tables.get("manual_requests", "")
            if table and self._mysql_available():
                try:
                    placeholders, aliases = self._mysql_alias_where()
                    self._mysql_exec(
                        f"""
                        UPDATE `{table}`
                        SET status='launched', task_key=%s, launched_at=%s, note=NULL
                        WHERE id=%s AND host_name IN ({placeholders}) AND status='pending'
                        """,
                        (str(task_key), now, int(req_id), *aliases),
                    )
                    self.conn.execute(
                        """
                        UPDATE manual_requests
                        SET status='launched', task_key=?, launched_at=?, note=NULL
                        WHERE id=? AND request_key IS NULL AND status='pending'
                        """,
                        (str(task_key), now, int(req_id)),
                    )
                    self.conn.commit()
                    return
                except Exception:
                    pass

        super().mark_manual_request_launched(req_id, task_key, launched_at=now)

    @_task_store_serialized
    def finish_manual_request(self, req_id: int, status: str, note: str | None = None) -> None:
        now = time.time()
        if self._mysql_mode:
            table = self._mysql_tables.get("manual_requests", "")
            if table and self._mysql_available():
                try:
                    placeholders, aliases = self._mysql_alias_where()
                    self._mysql_exec(
                        f"""
                        UPDATE `{table}`
                        SET status=%s, note=%s, finished_at=%s
                        WHERE id=%s AND host_name IN ({placeholders}) AND status IN ('pending','launched')
                        """,
                        (str(status), note, now, int(req_id), *aliases),
                    )
                    self.conn.execute(
                        """
                        UPDATE manual_requests
                        SET status=?, note=?, finished_at=?
                        WHERE id=? AND request_key IS NULL AND status IN ('pending','launched')
                        """,
                        (str(status), note, now, int(req_id)),
                    )
                    self.conn.commit()
                    return
                except Exception:
                    pass

        super().finish_manual_request(req_id, status, note, finished_at=now)
