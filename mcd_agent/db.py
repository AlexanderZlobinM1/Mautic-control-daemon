from __future__ import annotations

import hashlib
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pymysql

from mcd_agent.models import DBConfig


_PAGE_HIT_NOTIFICATION_CLASS = "Mautic\\MessengerBundle\\Message\\PageHitNotification"
_PAGE_HIT_NOTIFICATION_CLASS_ESCAPED = _PAGE_HIT_NOTIFICATION_CLASS.replace("\\", "\\\\")
_PAGE_HIT_ID_RE = re.compile(r's:\d+:"(?:\x00[^"]+\x00)?hitId";i:(\d+);')
_PAGE_HIT_ID_JSON_RE = re.compile(r'"hit_?id"\s*:\s*(\d+)', re.IGNORECASE)


class MauticDB:
    def __init__(self, cfg: DBConfig) -> None:
        self.cfg = cfg

    @staticmethod
    def _is_local_host(host: str | None) -> bool:
        h = str(host or "").strip().lower()
        return h in {"", "_", "localhost", "127.0.0.1", "::1"}

    @staticmethod
    def _socket_candidates() -> list[str]:
        candidates = [
            "/var/run/mysqld/mysqld.sock",
            "/run/mysqld/mysqld.sock",
            "/tmp/mysql.sock",
            "/var/lib/mysql/mysql.sock",
        ]
        out: list[str] = []
        for raw in candidates:
            p = Path(raw)
            if p.exists() and p.is_socket():
                out.append(raw)
        return out

    def _connect_variants(self) -> list[dict[str, Any]]:
        base: dict[str, Any] = {
            "user": self.cfg.user,
            "password": self.cfg.password,
            "database": self.cfg.name,
            "charset": "utf8mb4",
            "autocommit": True,
            "cursorclass": pymysql.cursors.DictCursor,
            "connect_timeout": 5,
            # Some SQL-driven segment rebuild rules can run for minutes on very
            # large page_hits/lead tables. Keep DB socket alive long enough to
            # avoid false "Lost connection ... timed out" failures mid-query.
            "read_timeout": 1800,
            "write_timeout": 1800,
        }
        host_raw = str(self.cfg.host or "").strip()
        port = int(self.cfg.port or 3306)
        out: list[dict[str, Any]] = []
        seen: set[tuple[tuple[str, str], ...]] = set()

        def _add(kwargs: dict[str, Any]) -> None:
            key = tuple(sorted((str(k), str(v)) for k, v in kwargs.items()))
            if key in seen:
                return
            seen.add(key)
            out.append(kwargs)

        if self._is_local_host(host_raw):
            explicit_tcp = host_raw.lower() in {"127.0.0.1", "::1"}
            if explicit_tcp:
                _add({**base, "host": host_raw, "port": port})
            # Prefer unix socket on implicit local DBs because many hosts have
            # grants only for user@localhost and reject TCP loopback users.
            for sock in self._socket_candidates():
                _add({**base, "unix_socket": sock})
            if not explicit_tcp:
                _add({**base, "host": host_raw or "localhost", "port": port})
            _add({**base, "host": "localhost", "port": port})
            _add({**base, "host": "127.0.0.1", "port": port})
        else:
            _add({**base, "host": host_raw, "port": port})
        return out

    def _connect(self, *, timeout_sec: int | None = None) -> pymysql.connections.Connection:
        # Bound DB operations so one stuck query/socket cannot freeze loops.
        # Local DB auth layouts differ (localhost vs 127.0.0.1 grants), so we
        # try safe local fallbacks (including unix socket) before failing.
        last_error: Exception | None = None
        for kwargs in self._connect_variants():
            if timeout_sec is not None:
                kwargs.update(connect_timeout=timeout_sec, read_timeout=timeout_sec, write_timeout=timeout_sec)
            try:
                return pymysql.connect(**kwargs)
            except Exception as e:
                last_error = e
                continue
        if last_error is not None:
            raise last_error
        raise RuntimeError("mysql_connection_failed")

    def try_acquire_orphan_page_hits_cleanup_lock(self) -> pymysql.connections.Connection | None:
        conn = self._connect()
        lock_name = f"mcd:page_hits_orphan:{self.cfg.name}"[:64]
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT GET_LOCK(%s, 0) AS acquired", (lock_name,))
                row = cur.fetchone()
            if isinstance(row, dict) and int(row.get("acquired") or 0) == 1:
                return conn
        except Exception:
            conn.close()
            raise
        conn.close()
        return None

    @staticmethod
    def release_orphan_page_hits_cleanup_lock(conn: pymysql.connections.Connection | None) -> None:
        if conn is None:
            return
        # MariaDB releases every named lock owned by a connection when that
        # connection closes. Closing also avoids a separate RELEASE_LOCK race.
        conn.close()

    def try_acquire_empty_leads_cleanup_lock(self) -> pymysql.connections.Connection | None:
        """Acquire the short per-database empty-leads maintenance lock."""
        conn = self._connect()
        identity = f"{self.cfg.name}:{self.cfg.table_prefix}"
        digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:40]
        lock_name = f"mcd:empty_leads_cleanup:{digest}"
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT GET_LOCK(%s, 0) AS acquired", (lock_name,))
                row = cur.fetchone()
            if isinstance(row, dict) and int(row.get("acquired") or 0) == 1:
                return conn
        except Exception:
            conn.close()
            raise
        conn.close()
        return None

    @staticmethod
    def release_empty_leads_cleanup_lock(conn: pymysql.connections.Connection | None) -> None:
        if conn is None:
            return
        # Closing the owning connection releases the named lock and keeps the
        # maintenance window bounded even when the DELETE raises.
        conn.close()

    @staticmethod
    def _safe_column(name: str) -> str:
        raw = str(name or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_]+", raw):
            raise ValueError(f"unsafe column name: {name!r}")
        return raw

    def _table_columns(self, cur: Any, table: str) -> set[str]:
        cur.execute(f"SHOW COLUMNS FROM `{table}`")
        rows = cur.fetchall() or []
        out: set[str] = set()
        for row in rows:
            if isinstance(row, dict):
                name = row.get("Field")
            else:
                name = row[0] if row else None
            if name:
                out.add(str(name))
        return out

    def _render_query(self, query_template: str, context: dict[str, str] | None = None) -> str:
        now_utc = datetime.now(timezone.utc)
        params: dict[str, str] = {
            "prefix": self.cfg.table_prefix,
            "now_utc": now_utc.strftime("%Y-%m-%d %H:%M:%S"),
            "window_start_utc_24h": (now_utc - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S"),
            "window_start_utc_7d": (now_utc - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S"),
        }
        if context:
            params.update(context)
        return query_template.format(**params)

    def fetch_ids(self, query_template: str, limit: int, context: dict[str, str] | None = None) -> list[int]:
        query = self._render_query(query_template, context=context)
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(query)
                rows = cur.fetchall()
        out: list[int] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            first = next(iter(row.values()), None)
            try:
                out.append(int(first))
            except (TypeError, ValueError):
                continue
            if len(out) >= limit:
                break
        return out

    def fetch_rows(
        self,
        query_template: str,
        limit: int = 5000,
        context: dict[str, str] | None = None,
        *, statement_timeout_sec: int | None = None,
    ) -> list[dict[str, Any]]:
        query = self._render_query(query_template, context=context)
        with self._connect() as conn:
            with conn.cursor() as cur:
                if statement_timeout_sec is not None:
                    self._apply_statement_timeout(cur, statement_timeout_sec)
                cur.execute(query)
                rows = cur.fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            if isinstance(row, dict):
                out.append(row)
            if len(out) >= limit:
                break
        return out

    def fetch_count(self, query_template: str, context: dict[str, str] | None = None) -> int:
        query = self._render_query(query_template, context=context)
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(query)
                row: Any = cur.fetchone()
        if not isinstance(row, dict):
            return 0
        value = next(iter(row.values()), 0)
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0

    def fetch_message_queue_snapshot(self) -> dict[str, Any]:
        table = self._safe_table(f"{self.cfg.table_prefix}message_queue")
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SHOW TABLES LIKE %s", (table,))
                if cur.fetchone() is None:
                    raise RuntimeError("message_queue_table_missing")
                columns = self._table_columns(cur, table)

                if "success" in columns:
                    unsent = "COALESCE(`success`, 0) = 0"
                elif "status" in columns:
                    unsent = "COALESCE(`status`, 'pending') NOT IN ('sent', 'cancelled')"
                else:
                    raise RuntimeError("message_queue_state_columns_missing")

                if "attempts" in columns and "max_attempts" in columns:
                    processable = "COALESCE(`attempts`, 0) < COALESCE(`max_attempts`, 3)"
                    exhausted = "COALESCE(`attempts`, 0) >= COALESCE(`max_attempts`, 3)"
                elif "attempts" in columns:
                    processable = "COALESCE(`attempts`, 0) < 3"
                    exhausted = "COALESCE(`attempts`, 0) >= 3"
                else:
                    processable = "1 = 1"
                    exhausted = "1 = 0"

                if "scheduled_date" in columns:
                    due = "(`scheduled_date` IS NULL OR `scheduled_date` <= UTC_TIMESTAMP())"
                    future = "`scheduled_date` > UTC_TIMESTAMP()"
                    next_scheduled = (
                        f"MIN(CASE WHEN {unsent} AND {processable} AND {future} "
                        "THEN `scheduled_date` ELSE NULL END)"
                    )
                else:
                    due = "1 = 1"
                    future = "1 = 0"
                    next_scheduled = "NULL"

                query = (
                    "SELECT "
                    f"SUM(CASE WHEN {unsent} THEN 1 ELSE 0 END) AS total, "
                    f"SUM(CASE WHEN {unsent} AND {processable} AND {due} THEN 1 ELSE 0 END) AS due, "
                    f"SUM(CASE WHEN {unsent} AND {exhausted} THEN 1 ELSE 0 END) AS exhausted, "
                    f"SUM(CASE WHEN {unsent} AND {processable} AND {future} THEN 1 ELSE 0 END) AS future, "
                    f"{next_scheduled} AS next_scheduled_at "
                    f"FROM `{table}`"
                )
                cur.execute(query)
                row = cur.fetchone() or {}

        def _count(name: str) -> int:
            try:
                return max(0, int(row.get(name) or 0))
            except (TypeError, ValueError):
                return 0

        next_value = row.get("next_scheduled_at")
        if isinstance(next_value, datetime):
            next_text: str | None = next_value.replace(tzinfo=timezone.utc).isoformat()
        else:
            next_text = str(next_value).strip() if next_value else None
        return {
            "total": _count("total"),
            "due": _count("due"),
            "exhausted": _count("exhausted"),
            "future": _count("future"),
            "next_scheduled_at": next_text,
            "error": "",
        }

    def fetch_segment_definitions(self, segment_ids: list[int]) -> list[dict[str, Any]]:
        ids = list(dict.fromkeys(int(x) for x in segment_ids if int(x) > 0))
        if not ids:
            return []
        prefix = str(self.cfg.table_prefix or "")
        table_segments = self._safe_table(f"{prefix}lead_lists")
        placeholders = ",".join(["%s"] * len(ids))
        query = (
            f"SELECT id, name, filters, checked_out, checked_out_by_user, "
            f"date_modified, last_built_date "
            f"FROM `{table_segments}` "
            f"WHERE id IN ({placeholders})"
        )
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(query, tuple(ids))
                rows = cur.fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            if isinstance(row, dict):
                out.append(row)
        return out

    def fetch_published_segment_filters(self) -> list[dict[str, Any]]:
        prefix = str(self.cfg.table_prefix or "")
        table_segments = self._safe_table(f"{prefix}lead_lists")
        query = (
            f"SELECT id, name, filters, date_modified, last_built_date "
            f"FROM `{table_segments}` "
            f"WHERE is_published = 1 "
            f"ORDER BY id ASC"
        )
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(query)
                rows = cur.fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            if isinstance(row, dict):
                out.append(row)
        return out

    def fetch_all_segment_filters(self) -> list[dict[str, Any]]:
        prefix = str(self.cfg.table_prefix or "")
        table_segments = self._safe_table(f"{prefix}lead_lists")
        query = (
            f"SELECT id, name, is_published, filters "
            f"FROM `{table_segments}` "
            f"ORDER BY id ASC"
        )
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(query)
                rows = cur.fetchall()
        return [dict(row) for row in rows if isinstance(row, dict)]

    def disable_segments(
        self,
        segment_ids: list[int],
        *,
        issue_id: str,
        reason: str,
        actor: str,
        segment_contexts: dict[int, dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        ids = list(dict.fromkeys(int(x) for x in segment_ids if int(x) > 0))
        if not ids:
            raise ValueError("no segment IDs supplied")
        prefix = str(self.cfg.table_prefix or "")
        table_segments = self._safe_table(f"{prefix}lead_lists")
        placeholders = ",".join(["%s"] * len(ids))
        remediation_ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        contexts = segment_contexts if isinstance(segment_contexts, dict) else {}

        def marker_for(segment_id: int) -> str:
            context = contexts.get(segment_id) if isinstance(contexts.get(segment_id), dict) else {}
            return (
                "[MCD safety {ts}; issue={issue}; actor={actor}] {reason}"
            ).format(
                ts=remediation_ts,
                issue=str(context.get("issue_id") or issue_id or "logical_issue")[:255],
                actor=str(actor or "Emmy Starwell")[:120],
                reason=str(context.get("reason") or reason or "logical issue")[:1500],
            )

        markers: dict[int, str] = {}
        conn = self._connect()
        try:
            conn.begin()
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT id,name,description,is_published,date_modified "
                    f"FROM `{table_segments}` WHERE id IN ({placeholders}) FOR UPDATE",
                    tuple(ids),
                )
                before = [dict(row) for row in (cur.fetchall() or []) if isinstance(row, dict)]
                found = {int(row.get("id") or 0) for row in before}
                missing = sorted(set(ids) - found)
                if missing:
                    raise ValueError("segments disappeared before remediation: " + ",".join(map(str, missing)))
                for row in before:
                    segment_id = int(row.get("id") or 0)
                    if int(row.get("is_published") or 0) == 0:
                        continue
                    marker = marker_for(segment_id)
                    markers[segment_id] = marker
                    description = str(row.get("description") or "").rstrip()
                    if marker not in description:
                        description = (description + "\n\n" + marker).strip()
                    cur.execute(
                        f"UPDATE `{table_segments}` "
                        f"SET is_published=0,description=%s,date_modified=UTC_TIMESTAMP() "
                        f"WHERE id=%s AND is_published=1",
                        (description, segment_id),
                    )
                cur.execute(
                    f"SELECT id,name,description,is_published,date_modified "
                    f"FROM `{table_segments}` WHERE id IN ({placeholders}) ORDER BY id ASC",
                    tuple(ids),
                )
                after = [dict(row) for row in (cur.fetchall() or []) if isinstance(row, dict)]
            conn.commit()
            return {
                "before": before,
                "after": after,
                "marker": markers.get(ids[0], "") if len(ids) == 1 else "",
                "markers": markers,
            }
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def fetch_lead_columns(self) -> set[str]:
        prefix = str(self.cfg.table_prefix or "")
        table_leads = f"{prefix}leads"
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT COLUMN_NAME
                    FROM information_schema.COLUMNS
                    WHERE TABLE_SCHEMA = DATABASE()
                      AND TABLE_NAME = %s
                    """,
                    (table_leads,),
                )
                rows = cur.fetchall()
        out: set[str] = set()
        for row in rows:
            if isinstance(row, dict):
                raw = str(row.get("COLUMN_NAME") or row.get("column_name") or "").strip()
                if raw:
                    out.add(raw)
        return out

    def table_has_column(self, table_template: str, column: str) -> bool:
        table = str(table_template or "").format(prefix=str(self.cfg.table_prefix or ""))
        column = self._safe_column(column)
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT 1
                    FROM information_schema.COLUMNS
                    WHERE TABLE_SCHEMA = DATABASE()
                      AND TABLE_NAME = %s
                      AND COLUMN_NAME = %s
                    LIMIT 1
                    """,
                    (table, column),
                )
                row = cur.fetchone()
        return bool(row)

    def execute_sql_template(self, query_template: str, context: dict[str, str] | None = None) -> int:
        query = self._render_query(query_template, context=context)
        with self._connect() as conn:
            with conn.cursor() as cur:
                affected = cur.execute(query)
        try:
            return int(affected)
        except (TypeError, ValueError):
            return 0

    def recover_orphaned_imports(self, import_dir: str, grace_sec: int = 60, limit: int = 20) -> int:
        """
        Recover abandoned background/manual imports without a live worker.

        Mautic 4/5/6/7 use numeric import statuses consistently:
        2 = IN_PROGRESS, 6 = MANUAL and 7 = DELAYED. Manual recovery waits at
        least two hours without a database update. Core ghost cleanup
        marks rows failed while deleting files, which is too destructive for
        short-lived CLI crashes. MCD only calls this after proving no
        mautic:import process is alive for the instance.
        """
        try:
            grace = max(30, int(grace_sec or 0))
        except (TypeError, ValueError):
            grace = 60
        try:
            max_rows = max(1, min(100, int(limit or 20)))
        except (TypeError, ValueError):
            max_rows = 20
        table = self._safe_table(f"{self.cfg.table_prefix}imports")
        base_dir = Path(str(import_dir or "")).resolve()
        instance_root = base_dir.parent.parent

        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT `id`, `file`, `dir`, `status`, `line_count`,
                           COALESCE(`date_modified`, `date_started`, `date_added`) AS `last_change`,
                           CAST(`properties` AS CHAR) AS `snapshot_properties`,
                           `inserted_count`, `updated_count`, `ignored_count`,
                           CAST(COALESCE(JSON_UNQUOTE(JSON_EXTRACT(`properties`, '$.line')), '0') AS UNSIGNED) AS `last_line`
                    FROM `{table}`
                    WHERE `is_published` = 1
                      AND `date_ended` IS NULL
                      AND ((`status` = 2 AND COALESCE(`date_modified`, `date_started`, `date_added`)
                            < DATE_SUB(UTC_TIMESTAMP(), INTERVAL %s SECOND))
                        OR (`status` = 6 AND COALESCE(`date_modified`, `date_started`, `date_added`)
                            < DATE_SUB(UTC_TIMESTAMP(), INTERVAL %s SECOND)))
                    ORDER BY `last_change` ASC, `id` ASC
                    LIMIT %s
                    """,
                    (grace, max(7200, grace), max_rows),
                )
                rows = cur.fetchall() or []
                recovered = 0
                for row in rows:
                    try:
                        import_id = int(row.get("id") or 0)
                        line_count = int(row.get("line_count") or 0)
                        last_line = int(row.get("last_line") or 0)
                    except Exception:
                        continue
                    file_name = str(row.get("file") or "")
                    if import_id <= 0 or not file_name or Path(file_name).name != file_name:
                        continue
                    if line_count > 0 and last_line >= line_count:
                        continue
                    try:
                        directory = Path(str(row.get("dir") or base_dir)).resolve()
                        path = (directory / file_name).resolve()
                        if instance_root not in path.parents or path.parent != directory:
                            continue
                        try:
                            path.stat()
                            if not path.is_file() or not os.access(path, os.R_OK):
                                continue
                            available = True
                        except FileNotFoundError:
                            available = False
                    except OSError:
                        continue
                    next_status = 7 if available else 4
                    affected = cur.execute(
                        f"""
                        UPDATE `{table}`
                        SET `status` = %s,
                            `date_ended` = CASE WHEN %s = 4 THEN UTC_TIMESTAMP() ELSE NULL END,
                            `date_modified` = UTC_TIMESTAMP()
                        WHERE `id` = %s
                          AND `is_published` = 1 AND `status` = %s
                          AND `date_ended` IS NULL
                          AND COALESCE(`date_modified`, `date_started`, `date_added`) = %s
                          AND CAST(`properties` AS CHAR) <=> %s
                          AND `line_count` = %s
                          AND `inserted_count` = %s AND `updated_count` = %s AND `ignored_count` = %s
                          AND `file` = %s AND `dir` <=> %s
                        """,
                        (next_status, next_status, import_id, row["status"], row["last_change"],
                         row["snapshot_properties"], line_count, row["inserted_count"], row["updated_count"],
                         row["ignored_count"], file_name, row["dir"]),
                    )
                    if affected:
                        recovered += 1
                        logging.warning(
                            "import orphan recovery id=%s previous_status=%s status=%s reason=%s",
                            import_id, row["status"], next_status,
                            "csv_preserved_requeued" if available else "csv_missing_failed",
                        )
        return recovered

    def align_plugin_version(self, bundle: str, version: str) -> int:
        """
        Align one Mautic plugin DB row to the installed bundle version.

        This is used as a narrow installer-side workaround for Mautic 6 reloads
        where plugins without Doctrine entity metadata can crash core update
        handling before reload completes.
        """
        bundle_clean = str(bundle or "").strip()
        version_clean = str(version or "").strip()
        if not bundle_clean or not version_clean:
            return 0
        table = self._safe_table(f"{self.cfg.table_prefix}plugins")
        with self._connect() as conn:
            with conn.cursor() as cur:
                columns = self._table_columns(cur, table)
                if "version" not in columns:
                    return 0
                if "bundle" in columns:
                    match_column = "bundle"
                elif "name" in columns:
                    match_column = "name"
                else:
                    return 0
                affected = cur.execute(
                    f"UPDATE `{table}` "
                    f"SET `version`=%s "
                    f"WHERE `{match_column}`=%s "
                    "AND (`version` IS NULL OR `version`<>%s)",
                    (version_clean, bundle_clean, version_clean),
                )
        try:
            return int(affected)
        except (TypeError, ValueError):
            return 0

    def has_installed_plugin_matching(self, bundle_fragment: str) -> bool:
        """Return whether Mautic has a non-missing plugin matching a fragment.

        Mautic's plugin registry does not expose an enable flag. Optional
        scheduler behavior is enabled separately through its explicit runtime
        setting; this check only confirms that the bundle is installed and
        recognized by Mautic rather than being a stale filesystem directory.
        """
        fragment = str(bundle_fragment or "").strip().lower()
        if not fragment:
            return False
        table = self._safe_table(f"{self.cfg.table_prefix}plugins")
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    columns = self._table_columns(cur, table)
                    if "bundle" in columns:
                        bundle_column = "bundle"
                    elif "name" in columns:
                        bundle_column = "name"
                    else:
                        return False
                    where = f"LOWER(`{bundle_column}`) LIKE %s"
                    if "is_missing" in columns:
                        where += " AND COALESCE(`is_missing`, 0) = 0"
                    cur.execute(f"SELECT 1 FROM `{table}` WHERE {where} LIMIT 1", (f"%{fragment}%",))
                    return bool(cur.fetchone())
        except Exception:
            # Fail closed. A scheduler must never run an optional plugin when
            # Mautic's plugin registry cannot be read.
            return False

    @staticmethod
    def _apply_statement_timeout(cur: Any, timeout_sec: int | None) -> None:
        """Best-effort per-session cap for SQL segment rebuild statements."""
        try:
            seconds = int(timeout_sec or 0)
        except (TypeError, ValueError):
            seconds = 0
        if seconds <= 0:
            return

        # MariaDB supports max_statement_time in seconds; MySQL supports
        # max_execution_time in milliseconds. Ignore unsupported variables so
        # mixed fleets keep working.
        for query, value in (
            ("SET SESSION max_statement_time=%s", seconds),
            ("SET SESSION max_execution_time=%s", seconds * 1000),
        ):
            try:
                cur.execute(query, (value,))
            except Exception:
                continue

    def rebuild_segment_membership(
        self,
        *,
        segment_id: int,
        select_query_template: str,
        context: dict[str, str] | None = None,
        statement_timeout_sec: int | None = 1800,
    ) -> dict[str, Any]:
        """
        Rebuild one segment directly in DB:
        - execute provided SELECT (must expose `lead_id` column)
        - replace rows in <prefix>lead_lists_leads for this segment
        - update <prefix>lead_lists build metadata
        """
        select_query = self._render_query(select_query_template, context=context).strip()
        if select_query.endswith(";"):
            select_query = select_query[:-1].strip()
        if not select_query:
            raise ValueError("empty_select_query")

        prefix = str(self.cfg.table_prefix or "")
        table_segment_links = self._safe_table(f"{prefix}lead_lists_leads")
        table_segments = self._safe_table(f"{prefix}lead_lists")
        temp_table = "mcd_tmp_segment_leads"
        sid = int(segment_id)
        started = time.monotonic()

        with self._connect() as conn:
            try:
                with conn.cursor() as cur:
                    self._apply_statement_timeout(cur, statement_timeout_sec)
                    segment_columns = self._table_columns(cur, table_segments)
                    cur.execute(
                        f"CREATE TEMPORARY TABLE IF NOT EXISTS `{temp_table}` ("
                        " `lead_id` BIGINT UNSIGNED NOT NULL,"
                        " PRIMARY KEY (`lead_id`)"
                        ") ENGINE=InnoDB"
                    )
                    cur.execute(f"TRUNCATE TABLE `{temp_table}`")
                    cur.execute(
                        "INSERT IGNORE INTO `{tmp}` (`lead_id`) "
                        "SELECT DISTINCT CAST(src.lead_id AS UNSIGNED) "
                        "FROM ({sel}) src "
                        "WHERE src.lead_id IS NOT NULL".format(tmp=temp_table, sel=select_query)
                    )
                    cur.execute(f"SELECT COUNT(*) AS cnt FROM `{temp_table}`")
                    row = cur.fetchone()
                    selected_count = int((row or {}).get("cnt") or 0)

                    conn.autocommit(False)
                    cur.execute(f"DELETE FROM `{table_segment_links}` WHERE `leadlist_id`=%s", (sid,))
                    deleted_count = int(cur.rowcount or 0)
                    cur.execute(
                        "INSERT INTO `{tbl}` "
                        "(`leadlist_id`,`lead_id`,`date_added`,`manually_removed`,`manually_added`) "
                        "SELECT %s, t.lead_id, NOW(), 0, 0 "
                        "FROM `{tmp}` t "
                        "INNER JOIN `{leads}` l ON l.`id`=t.`lead_id`".format(
                            tbl=table_segment_links,
                            tmp=temp_table,
                            leads=self._safe_table(f"{prefix}leads"),
                        ),
                        (sid,),
                    )
                    inserted_count = int(cur.rowcount or 0)
                    elapsed_sec = max(0.01, float(time.monotonic() - started))

                    # Mautic treats a segment as needing rebuild when
                    # date_modified >= last_built_date. Keep the real
                    # definition-modified timestamp if present, but guarantee
                    # the built marker is strictly newer than it.
                    set_clauses: list[str] = []
                    params: list[Any] = []
                    for col in ("checked_out", "checked_out_by", "checked_out_by_user"):
                        if col in segment_columns:
                            set_clauses.append(f"`{self._safe_column(col)}`=NULL")
                    if "date_modified" in segment_columns:
                        set_clauses.append(
                            "`date_modified`=CASE "
                            "WHEN `date_modified` IS NULL OR `date_modified` >= NOW() "
                            "THEN DATE_SUB(NOW(), INTERVAL 1 SECOND) "
                            "ELSE `date_modified` END"
                        )
                    if "last_built_date" in segment_columns:
                        set_clauses.append("`last_built_date`=NOW()")
                    if "last_built_time" in segment_columns:
                        set_clauses.append("`last_built_time`=%s")
                        params.append(elapsed_sec)
                    if set_clauses:
                        params.append(sid)
                        cur.execute(
                            f"UPDATE `{table_segments}` SET {', '.join(set_clauses)} WHERE `id`=%s",
                            tuple(params),
                        )
                conn.commit()
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass
                raise
            finally:
                try:
                    conn.autocommit(True)
                except Exception:
                    pass
                try:
                    with conn.cursor() as cur:
                        cur.execute(f"DROP TEMPORARY TABLE IF EXISTS `{temp_table}`")
                except Exception:
                    pass

        return {
            "segment_id": sid,
            "selected_count": selected_count,
            "deleted_count": deleted_count,
            "inserted_count": inserted_count,
            "duration_sec": max(0.0, float(time.monotonic() - started)),
        }

    def cleanup_stale_checked_out_locks(
        self,
        *,
        cutoff_utc: str,
        max_rows: int = 20,
        skip_segment_ids: set[int] | None = None,
        skip_campaign_ids: set[int] | None = None,
    ) -> dict[str, Any]:
        prefix = str(self.cfg.table_prefix or "")
        table_segments = self._safe_table(f"{prefix}lead_lists")
        table_campaigns = self._safe_table(f"{prefix}campaigns")
        seg_limit = max(1, int(max_rows))
        camp_limit = max(1, int(max_rows))
        skip_segment_ids = {int(x) for x in (skip_segment_ids or set()) if int(x) > 0}
        skip_campaign_ids = {int(x) for x in (skip_campaign_ids or set()) if int(x) > 0}

        def _fetch_rows(table: str, limit: int) -> list[dict[str, Any]]:
            query = (
                f"SELECT id, name, checked_out, checked_out_by_user "
                f"FROM `{table}` "
                f"WHERE checked_out IS NOT NULL AND checked_out < %s "
                f"ORDER BY checked_out ASC, id ASC "
                f"LIMIT {limit}"
            )
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(query, (str(cutoff_utc),))
                    rows = cur.fetchall()
            out: list[dict[str, Any]] = []
            for row in rows:
                if isinstance(row, dict):
                    out.append(row)
            return out

        def _clear_rows(table: str, ids: list[int]) -> int:
            if not ids:
                return 0
            placeholders = ",".join(["%s"] * len(ids))
            query = (
                f"UPDATE `{table}` "
                "SET `checked_out`=NULL, `checked_out_by`=NULL, `checked_out_by_user`=NULL "
                f"WHERE id IN ({placeholders})"
            )
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(query, tuple(int(x) for x in ids))
                    affected = int(cur.rowcount or 0)
            return affected

        stale_segments = [row for row in _fetch_rows(table_segments, seg_limit) if int(row.get("id") or 0) not in skip_segment_ids]
        stale_campaigns = [row for row in _fetch_rows(table_campaigns, camp_limit) if int(row.get("id") or 0) not in skip_campaign_ids]

        cleared_segments = _clear_rows(table_segments, [int(row.get("id") or 0) for row in stale_segments])
        cleared_campaigns = _clear_rows(table_campaigns, [int(row.get("id") or 0) for row in stale_campaigns])

        return {
            "segments": stale_segments,
            "campaigns": stale_campaigns,
            "cleared_segments": int(cleared_segments),
            "cleared_campaigns": int(cleared_campaigns),
            "cutoff_utc": str(cutoff_utc),
        }

    @staticmethod
    def _safe_ident(raw: str) -> str:
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", raw or ""):
            raise ValueError(f"Unsafe SQL identifier: {raw!r}")
        return raw

    @staticmethod
    def _safe_table(raw: str) -> str:
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", raw or ""):
            raise ValueError(f"Unsafe SQL table: {raw!r}")
        return raw

    def count_contacts_without_comm(
        self,
        *,
        email_field: str,
        phone_field: str,
        mode: str = "email_and_mobile",
    ) -> int:
        table = self._safe_table(f"{self.cfg.table_prefix}leads")
        email = self._safe_ident(email_field)
        if str(mode).strip().lower() == "email_only":
            where = f"(`{email}` IS NULL OR `{email}` = '')"
        else:
            phone = self._safe_ident(phone_field)
            where = (
                f"(`{email}` IS NULL OR `{email}` = '') "
                f"AND (`{phone}` IS NULL OR `{phone}` = '')"
            )
        query = f"SELECT COUNT(*) AS cnt FROM `{table}` WHERE {where}"
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(query)
                row: Any = cur.fetchone()
        if not isinstance(row, dict):
            return 0
        value = next(iter(row.values()), 0)
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0

    def delete_contacts_without_comm(
        self,
        *,
        email_field: str,
        phone_field: str,
        mode: str = "email_and_mobile",
        max_delete: int,
    ) -> int:
        table = self._safe_table(f"{self.cfg.table_prefix}leads")
        email = self._safe_ident(email_field)
        if str(mode).strip().lower() == "email_only":
            where = f"(`{email}` IS NULL OR `{email}` = '')"
        else:
            phone = self._safe_ident(phone_field)
            where = (
                f"(`{email}` IS NULL OR `{email}` = '') "
                f"AND (`{phone}` IS NULL OR `{phone}` = '')"
            )
        limit = max(0, int(max_delete))
        query = f"DELETE FROM `{table}` WHERE {where}"
        if limit > 0:
            query += f" LIMIT {limit}"
        with self._connect() as conn:
            with conn.cursor() as cur:
                affected = cur.execute(query)
        try:
            return int(affected)
        except (TypeError, ValueError):
            return 0

    def _table_index_columns(self, table: str, index_name: str) -> tuple[str, ...]:
        query = f"SHOW INDEX FROM `{table}` WHERE Key_name=%s"
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(query, (str(index_name),))
                rows: Any = cur.fetchall()
        ordered: list[tuple[int, str]] = []
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            try:
                sequence = int(row.get("Seq_in_index") or 0)
            except (TypeError, ValueError):
                continue
            column = str(row.get("Column_name") or "").strip()
            if sequence > 0 and column:
                ordered.append((sequence, column))
        return tuple(column for _sequence, column in sorted(ordered))

    def _page_hits_index_hint(self, table: str) -> str:
        if self._table_index_columns(table, "idx_mcd_ph_lead_date") == ("lead_id", "date_hit", "id"):
            return "FORCE INDEX (`idx_mcd_ph_lead_date`)"
        return ""

    def orphan_page_hits_cleanup_index_ready(self) -> bool:
        table = self._safe_table(f"{self.cfg.table_prefix}page_hits")
        return self._table_index_columns(table, "idx_mcd_ph_lead_date") == ("lead_id", "date_hit", "id")

    def _existing_table_columns(self, table: str) -> set[str] | None:
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    return self._table_columns(cur, table)
        except Exception:
            return None

    def _messenger_messages_table(self) -> tuple[str | None, set[str]]:
        prefix = str(self.cfg.table_prefix or "")
        candidates = []
        if prefix:
            candidates.append(f"{prefix}messenger_messages")
        candidates.append("messenger_messages")
        seen: set[str] = set()
        for raw in candidates:
            table = self._safe_table(raw)
            if table in seen:
                continue
            seen.add(table)
            columns = self._existing_table_columns(table)
            if columns and {"id", "body"}.issubset(columns):
                return table, columns
        return None, set()

    @staticmethod
    def extract_page_hit_notification_hit_id(body: Any) -> int | None:
        raw = body.decode("utf-8", errors="ignore") if isinstance(body, bytes) else str(body or "")
        if _PAGE_HIT_NOTIFICATION_CLASS not in raw and _PAGE_HIT_NOTIFICATION_CLASS_ESCAPED not in raw:
            return None
        for pattern in (_PAGE_HIT_ID_RE, _PAGE_HIT_ID_JSON_RE):
            m = pattern.search(raw)
            if not m:
                continue
            try:
                return int(m.group(1))
            except (TypeError, ValueError):
                return None
        return None

    def delete_orphan_page_hit_notifications(
        self,
        *,
        cutoff_utc: str,
        batch_size: int,
    ) -> dict[str, Any]:
        """Drop stale Doctrine messenger PageHitNotification rows with missing hits.

        This replaces the retired MCD PageHitNotificationHandler core patch with
        daemon-side cleanup. It only deletes old queue rows that explicitly carry
        a PageHitNotification payload and whose referenced page hit is absent.
        """

        message_table, message_columns = self._messenger_messages_table()
        if not message_table:
            return {"status": "skip", "reason": "messenger_messages_table_missing", "deleted": 0}

        page_hits_table = self._safe_table(f"{self.cfg.table_prefix}page_hits")
        if self._existing_table_columns(page_hits_table) is None:
            return {"status": "skip", "reason": "page_hits_table_missing", "deleted": 0}

        limit = max(1, int(batch_size))
        where = "WHERE `body` LIKE %s"
        params: list[Any] = ["%PageHitNotification%"]
        if "created_at" in message_columns:
            where += " AND `created_at` < %s"
            params.append(str(cutoff_utc))
        if "delivered_at" in message_columns:
            where += " AND `delivered_at` IS NULL"

        query = (
            f"SELECT `id`, `body` FROM `{message_table}` "
            f"{where} "
            "ORDER BY `id` ASC "
            "LIMIT %s"
        )
        params.append(limit)

        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(query, tuple(params))
                rows = cur.fetchall() or []

        candidate_ids_by_hit: dict[int, list[int]] = {}
        invalid_message_ids: list[int] = []
        scanned = 0
        for row in rows:
            if not isinstance(row, dict):
                continue
            scanned += 1
            try:
                message_id = int(row.get("id"))
            except (TypeError, ValueError):
                continue
            hit_id = self.extract_page_hit_notification_hit_id(row.get("body"))
            if hit_id is None:
                continue
            if hit_id <= 0:
                invalid_message_ids.append(message_id)
                continue
            candidate_ids_by_hit.setdefault(hit_id, []).append(message_id)

        existing_hit_ids: set[int] = set()
        hit_ids = sorted(candidate_ids_by_hit)
        if hit_ids:
            placeholders = ",".join(["%s"] * len(hit_ids))
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(f"SELECT `id` FROM `{page_hits_table}` WHERE `id` IN ({placeholders})", tuple(hit_ids))
                    for row in cur.fetchall() or []:
                        if not isinstance(row, dict):
                            continue
                        try:
                            existing_hit_ids.add(int(row.get("id")))
                        except (TypeError, ValueError):
                            pass

        orphan_message_ids = list(invalid_message_ids)
        for hit_id, message_ids in candidate_ids_by_hit.items():
            if hit_id not in existing_hit_ids:
                orphan_message_ids.extend(message_ids)

        if not orphan_message_ids:
            return {
                "status": "ok",
                "table": message_table,
                "scanned": scanned,
                "deleted": 0,
                "orphan_hits": 0,
                "invalid_hits": len(invalid_message_ids),
            }

        unique_message_ids = sorted(set(orphan_message_ids))
        placeholders = ",".join(["%s"] * len(unique_message_ids))
        with self._connect() as conn:
            with conn.cursor() as cur:
                deleted = int(
                    cur.execute(
                        f"DELETE FROM `{message_table}` WHERE `id` IN ({placeholders})",
                        tuple(unique_message_ids),
                    )
                    or 0
                )

        return {
            "status": "ok",
            "table": message_table,
            "scanned": scanned,
            "deleted": deleted,
            "orphan_hits": len([hit_id for hit_id in hit_ids if hit_id not in existing_hit_ids]),
            "invalid_hits": len(invalid_message_ids),
        }

    def preview_orphan_page_hits_batch(
        self,
        *,
        cutoff_utc: str,
        batch_size: int,
    ) -> dict[str, Any]:
        table = self._safe_table(f"{self.cfg.table_prefix}page_hits")
        limit = max(1, int(batch_size))
        hint = self._page_hits_index_hint(table)
        query = (
            "SELECT "
            " COUNT(*) AS preview_count, "
            " MIN(batch.id) AS min_id, "
            " MAX(batch.id) AS max_id, "
            " MIN(batch.date_hit) AS min_date_hit, "
            " MAX(batch.date_hit) AS max_date_hit "
            "FROM ("
            f" SELECT `id`, `date_hit` FROM `{table}` {hint} "
            " WHERE `lead_id` IS NULL "
            "   AND (`date_hit` IS NULL OR `date_hit` < %s) "
            " ORDER BY `date_hit` ASC, `id` ASC "
            " LIMIT %s"
            ") batch"
        )
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(query, (str(cutoff_utc), limit))
                row: Any = cur.fetchone()
        if not isinstance(row, dict):
            return {
                "preview_count": 0,
                "min_id": None,
                "max_id": None,
                "min_date_hit": None,
                "max_date_hit": None,
            }
        return {
            "preview_count": int(row.get("preview_count") or 0),
            "min_id": row.get("min_id"),
            "max_id": row.get("max_id"),
            "min_date_hit": row.get("min_date_hit"),
            "max_date_hit": row.get("max_date_hit"),
        }

    def delete_orphan_page_hits(
        self,
        *,
        cutoff_utc: str,
        batch_size: int,
        max_batches: int,
        sleep_sec: float,
        max_run_sec: int,
    ) -> dict[str, Any]:
        table = self._safe_table(f"{self.cfg.table_prefix}page_hits")
        limit = max(1, int(batch_size))
        batches_left = max(1, int(max_batches))
        pause_sec = max(0.0, float(sleep_sec))
        run_budget_sec = max(1, int(max_run_sec))
        hint = self._page_hits_index_hint(table)
        delete_sql = (
            f"DELETE FROM `{table}` "
            "WHERE `id` IN ("
            "  SELECT doomed.id FROM ("
            f"    SELECT `id` FROM `{table}` {hint} "
            "    WHERE `lead_id` IS NULL "
            "      AND (`date_hit` IS NULL OR `date_hit` < %s) "
            "    ORDER BY `date_hit` ASC, `id` ASC "
            "    LIMIT %s"
            "  ) doomed"
            ")"
        )
        started = time.monotonic()
        total_deleted = 0
        batches_run = 0
        last_deleted = 0
        stop_reason = "empty"
        with self._connect() as conn:
            while batches_run < batches_left:
                elapsed = float(time.monotonic() - started)
                if elapsed >= run_budget_sec:
                    stop_reason = "max_run_sec"
                    break
                with conn.cursor() as cur:
                    affected = int(cur.execute(delete_sql, (str(cutoff_utc), limit)) or 0)
                last_deleted = affected
                if affected <= 0:
                    stop_reason = "empty"
                    break
                total_deleted += affected
                batches_run += 1
                if batches_run >= batches_left:
                    stop_reason = "max_batches"
                    break
                if pause_sec > 0:
                    time.sleep(pause_sec)
        return {
            "batches_run": batches_run,
            "total_deleted": total_deleted,
            "last_deleted": last_deleted,
            "elapsed_sec": max(0.0, float(time.monotonic() - started)),
            "stop_reason": stop_reason,
            "cutoff_utc": str(cutoff_utc),
            "batch_size": limit,
        }

    def delete_empty_leads(
        self,
        *,
        mode: str,
        batch_size: int,
        max_batches: int,
        cutoff_utc: str | None,
        required_empty_fields: list[str] | tuple[str, ...] = (),
    ) -> dict[str, Any]:
        """
        Delete contacts that are unusable for import/matching.

        Select the bounded ID set inside a short transaction and delete that
        exact set.  Avoid a self-referencing DELETE subquery: the selected
        count must be the deleted count, or the transaction is rolled back.

        Supported modes are intentionally narrow and mirror MCC UI choices.
        Empty means NULL or an empty string; Mautic installations commonly use
        both representations for unusable contact values. Additional selected
        fields are schema-verified and ANDed with the mode. An explicit empty
        mode selects custom fields only; zero-length bytes distinguish empty
        custom values from numeric zero.
        """
        table = self._safe_table(f"{self.cfg.table_prefix}leads")
        if not isinstance(required_empty_fields, (list, tuple)) or len(required_empty_fields) > 32:
            raise ValueError("invalid_empty_leads_cleanup_fields")
        fields: list[str] = []
        seen: set[str] = set()
        for value in required_empty_fields:
            if not isinstance(value, str) or not value.strip() or len(value.strip()) > 64:
                raise ValueError("invalid_empty_leads_cleanup_field")
            field = self._safe_column(value.strip())
            if field.casefold() not in seen:
                seen.add(field.casefold())
                fields.append(field)
        if not isinstance(mode, str):
            raise ValueError("invalid_empty_leads_cleanup_mode")
        normalized_mode = mode.strip().lower()
        if normalized_mode == "email_or_mobile_null":
            normalized_mode = "both_null"
        email_empty = "(`email` IS NULL OR `email` = '')"
        mobile_empty = "(`mobile` IS NULL OR `mobile` = '')"
        if normalized_mode == "both_null":
            conditions = [email_empty, mobile_empty]
        elif normalized_mode == "email_null":
            conditions = [email_empty]
        elif normalized_mode == "mobile_null":
            conditions = [mobile_empty]
        elif normalized_mode in {"", "none"}:
            conditions = []
        else:
            raise ValueError(f"unsupported_empty_leads_cleanup_mode:{normalized_mode}")
        if not conditions and not fields:
            raise ValueError("empty_leads_cleanup_conditions_required")
        if cutoff_utc is None:
            cutoff: str | None = None
        else:
            cutoff = str(cutoff_utc).strip()
            if not cutoff:
                raise ValueError("empty_leads_cleanup_cutoff_required")
        limit = max(1, int(batch_size))
        batches_left = max(1, int(max_batches))
        age_clause = " AND `date_added` < %s" if cutoff is not None else ""
        started = time.monotonic()
        total_deleted = 0
        batches_run = 0
        last_deleted = 0
        stop_reason = "empty"
        selected_total = 0
        last_selected = 0
        with self._connect() as conn:
            if fields:
                with conn.cursor() as cur:
                    columns = self._table_columns(cur, table)
                observed = {column.casefold(): column for column in columns}
                resolved: list[str] = []
                for field in fields:
                    if field.casefold() not in observed:
                        raise ValueError(f"unsupported_empty_leads_cleanup_field:{field}")
                    resolved.append(self._safe_column(observed[field.casefold()]))
                fields = resolved
                conditions.extend(
                    f"(`{field}` IS NULL OR OCTET_LENGTH(`{field}`) = 0)" for field in fields
                )
            predicate = " AND ".join(conditions)
            select_sql = (
                f"SELECT `id` FROM `{table}` WHERE {predicate}{age_clause} "
                "ORDER BY `id` ASC LIMIT %s FOR UPDATE"
            )
            while batches_run < batches_left:
                conn.begin()
                try:
                    with conn.cursor() as cur:
                        params = (cutoff, limit) if cutoff is not None else (limit,)
                        cur.execute(select_sql, params)
                        rows = cur.fetchall() or []
                    selected_ids: list[int] = []
                    for row in rows:
                        value = row.get("id") if isinstance(row, dict) else (row[0] if row else None)
                        try:
                            lead_id = int(value)
                        except (TypeError, ValueError):
                            continue
                        if lead_id > 0:
                            selected_ids.append(lead_id)
                    selected_ids = list(dict.fromkeys(selected_ids))
                    last_selected = len(selected_ids)
                    selected_total += last_selected
                    if not selected_ids:
                        conn.commit()
                        stop_reason = "empty"
                        break
                    placeholders = ",".join(["%s"] * len(selected_ids))
                    delete_sql = f"DELETE FROM `{table}` WHERE `id` IN ({placeholders})"
                    with conn.cursor() as cur:
                        affected = int(cur.execute(delete_sql, tuple(selected_ids)) or 0)
                    if affected != len(selected_ids):
                        raise RuntimeError(
                            "empty_leads_cleanup_delete_underfill:"
                            f"selected={len(selected_ids)}:deleted={affected}"
                        )
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
                last_deleted = affected
                total_deleted += affected
                batches_run += 1
                if batches_run >= batches_left:
                    stop_reason = "max_batches"
                    break
        return {
            "mode": normalized_mode,
            "required_empty_fields": fields,
            "batches_run": batches_run,
            "total_deleted": total_deleted,
            "last_deleted": last_deleted,
            "elapsed_sec": max(0.0, float(time.monotonic() - started)),
            "stop_reason": stop_reason,
            "batch_size": limit,
            "cutoff_utc": cutoff,
            "age_filter_enabled": cutoff is not None,
            "selected_total": selected_total,
            "last_selected": last_selected,
        }

    def add_dnc_for_emails(
        self,
        emails: list[str],
        *,
        reason: int,
        comments: str,
        create_missing: bool = False,
    ) -> dict[str, Any]:
        """Reconcile email DNC state and optionally create missing contacts.

        Contact creation is serialized per normalized email with a database
        advisory lock. This keeps concurrent parser workers from creating the
        same minimal contact while preserving Mautic's existing contacts and
        channel-DNC uniqueness semantics.
        """
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in emails:
            email = str(raw or "").strip().lower()
            if not email or "@" not in email or email in seen:
                continue
            seen.add(email)
            cleaned.append(email)
        if not cleaned:
            return {
                "emails": 0,
                "matched_emails": 0,
                "contacts": 0,
                "created": 0,
                "added": 0,
                "existing": 0,
                "matching_existing": 0,
            }

        leads_table = self._safe_table(f"{self.cfg.table_prefix}leads")
        dnc_table = self._safe_table(f"{self.cfg.table_prefix}lead_donotcontact")
        placeholders = ",".join(["%s"] * len(cleaned))
        select_leads = (
            f"SELECT `id`, LOWER(`email`) AS email "
            f"FROM `{leads_table}` "
            f"WHERE LOWER(`email`) IN ({placeholders})"
        )
        with self._connect() as conn:
            with conn.cursor() as cur:
                for email in sorted(cleaned):
                    lock_name = f"mcd:monitored-email:{hashlib.sha256(email.encode('utf-8')).hexdigest()[:38]}"
                    cur.execute("SELECT GET_LOCK(%s, 5) AS acquired", (lock_name,))
                    lock_row = cur.fetchone() or {}
                    if not isinstance(lock_row, dict) or int(lock_row.get("acquired") or 0) != 1:
                        raise RuntimeError("monitored_email_contact_lock_timeout")
                cur.execute(select_leads, tuple(cleaned))
                rows = cur.fetchall() or []
                matched_emails = {
                    str(row.get("email") or "").strip().lower()
                    for row in rows
                    if isinstance(row, dict) and str(row.get("email") or "").strip()
                }
                created = 0
                if create_missing:
                    missing = [email for email in cleaned if email not in matched_emails]
                    columns: set[str] | None = None
                    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
                    for email in missing:
                        cur.execute(
                            f"SELECT `id` FROM `{leads_table}` WHERE LOWER(`email`)=%s LIMIT 1",
                            (email,),
                        )
                        if cur.fetchone():
                            continue
                        if columns is None:
                            columns = self._table_columns(cur, leads_table)
                        insert_values: list[tuple[str, object]] = [("email", email)]
                        for name, value in (
                            ("date_added", now),
                            ("date_identified", now),
                            ("is_published", 1),
                            ("points", 0),
                        ):
                            if name in columns:
                                insert_values.append((name, value))
                        names = ", ".join(f"`{name}`" for name, _value in insert_values)
                        placeholders_insert = ", ".join(["%s"] * len(insert_values))
                        cur.execute(
                            f"INSERT INTO `{leads_table}` ({names}) VALUES ({placeholders_insert})",
                            tuple(value for _name, value in insert_values),
                        )
                        created += 1
                    if missing:
                        cur.execute(select_leads, tuple(cleaned))
                        rows = cur.fetchall() or []
                        matched_emails = {
                            str(row.get("email") or "").strip().lower()
                            for row in rows
                            if isinstance(row, dict) and str(row.get("email") or "").strip()
                        }
                lead_ids: list[int] = []
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    try:
                        lead_id = int(row.get("id") or 0)
                    except Exception:
                        continue
                    if lead_id > 0:
                        lead_ids.append(lead_id)
                lead_ids = list(dict.fromkeys(lead_ids))
                if not lead_ids:
                    return {
                        "emails": len(cleaned),
                        "matched_emails": len(matched_emails),
                        "contacts": 0,
                        "created": created,
                        "added": 0,
                        "existing": 0,
                        "matching_existing": 0,
                    }

                lead_placeholders = ",".join(["%s"] * len(lead_ids))
                cur.execute(
                    f"SELECT `lead_id`, `reason` FROM `{dnc_table}` "
                    f"WHERE `channel`='email' AND `lead_id` IN ({lead_placeholders})",
                    tuple(lead_ids),
                )
                existing_rows = cur.fetchall() or []
                existing_ids: set[int] = set()
                matching_existing_ids: set[int] = set()
                for row in existing_rows:
                    if not isinstance(row, dict):
                        continue
                    try:
                        lead_id = int(row.get("lead_id") or 0)
                        existing_ids.add(lead_id)
                        if int(row.get("reason") or 0) == int(reason):
                            matching_existing_ids.add(lead_id)
                    except Exception:
                        continue
                to_add = [lead_id for lead_id in lead_ids if lead_id not in existing_ids]
                if to_add:
                    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
                    cur.executemany(
                        f"INSERT INTO `{dnc_table}` "
                        "(`lead_id`, `date_added`, `reason`, `channel`, `channel_id`, `comments`) "
                        "VALUES (%s, %s, %s, 'email', NULL, %s)",
                        [(lead_id, now, int(reason), str(comments or "")) for lead_id in to_add],
                    )
                return {
                    "emails": len(cleaned),
                    "matched_emails": len(matched_emails),
                    "contacts": len(lead_ids),
                    "created": created,
                    "added": len(to_add),
                    "existing": len(existing_ids),
                    "matching_existing": len(matching_existing_ids),
                }

    def remove_email_dnc_for_emails(self, emails: list[str]) -> dict[str, Any]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in emails:
            email = str(raw or "").strip().lower()
            if not email or "@" not in email or email in seen:
                continue
            seen.add(email)
            cleaned.append(email)
        if not cleaned:
            return {"emails": 0, "contacts": 0, "removed": 0}

        leads_table = self._safe_table(f"{self.cfg.table_prefix}leads")
        dnc_table = self._safe_table(f"{self.cfg.table_prefix}lead_donotcontact")
        placeholders = ",".join(["%s"] * len(cleaned))
        select_leads = (
            f"SELECT `id` "
            f"FROM `{leads_table}` "
            f"WHERE LOWER(`email`) IN ({placeholders})"
        )
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(select_leads, tuple(cleaned))
                rows = cur.fetchall() or []
                lead_ids: list[int] = []
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    try:
                        lead_id = int(row.get("id") or 0)
                    except Exception:
                        continue
                    if lead_id > 0:
                        lead_ids.append(lead_id)
                lead_ids = list(dict.fromkeys(lead_ids))
                if not lead_ids:
                    return {"emails": len(cleaned), "contacts": 0, "removed": 0}
                lead_placeholders = ",".join(["%s"] * len(lead_ids))
                cur.execute(
                    f"DELETE FROM `{dnc_table}` "
                    f"WHERE `channel`='email' AND `lead_id` IN ({lead_placeholders})",
                    tuple(lead_ids),
                )
                return {
                    "emails": len(cleaned),
                    "contacts": len(lead_ids),
                    "removed": int(cur.rowcount or 0),
                }

    def fetch_processlist(self, *, limit: int = 500) -> list[dict[str, Any]]:
        query = "SHOW FULL PROCESSLIST"
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(query)
                rows = cur.fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            if isinstance(row, dict):
                out.append(row)
            if len(out) >= max(1, int(limit)):
                break
        return out

    def kill_query(self, process_id: int) -> None:
        pid = int(process_id)
        if pid <= 0:
            raise ValueError("invalid_mysql_process_id")
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(f"KILL QUERY {pid}")

    def kill_connection(self, process_id: int) -> None:
        pid = int(process_id)
        if pid <= 0:
            raise ValueError("invalid_mysql_process_id")
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(f"KILL CONNECTION {pid}")
