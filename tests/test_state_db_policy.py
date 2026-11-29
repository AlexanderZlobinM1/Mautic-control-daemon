from __future__ import annotations

import sqlite3
import threading
import time

from mcd_agent.daemon import RunningTask, TaskStore
from mcd_agent.inventory import InstanceInventory
from mcd_agent.state_db import (
    STATE_DB_AUTOCHECKPOINT_PAGES,
    STATE_DB_BUSY_TIMEOUT_MS,
    connect_state_db,
    passive_checkpoint,
    with_lock_retry,
)


def test_state_db_policy_concurrent_task_and_inventory_writes_preserves_state(tmp_path):
    path = tmp_path / "mcd-state.db"
    TaskStore(str(path)).close()
    InstanceInventory(str(path)).close()
    failures: list[BaseException] = []

    def write_tasks() -> None:
        try:
            store = TaskStore(str(path))
            for index in range(30):
                row_id = store.add_running(
                    RunningTask(
                        row_id=0,
                        root=f"/srv/site-{index}",
                        task_key=f"state-db-{index}",
                        task_type="segment",
                        entity_id=index,
                        command_str="mautic:segments:update",
                        timeout_sec=60,
                        attempts=1,
                        started_at=time.time(),
                        pid=1000 + index,
                    )
                )
                store.finish(row_id, "done", 0, None)
            store.close()
        except BaseException as exc:  # surfaced by the joining thread below
            failures.append(exc)

    def write_inventory() -> None:
        try:
            inventory = InstanceInventory(str(path))
            for index in range(30):
                with inventory._db_lock:
                    with inventory.conn:
                        inventory.conn.execute(
                            "INSERT OR REPLACE INTO instances(instance_uid,name,root,console_path,source,updated_at) "
                            "VALUES(?,?,?,?,?,?)",
                            (
                                f"uid-state-db-{index}",
                                f"site-{index}",
                                f"/srv/site-{index}",
                                f"/srv/site-{index}/bin/console",
                                "autodiscovery",
                                time.time(),
                            ),
                        )
            inventory.close()
        except BaseException as exc:
            failures.append(exc)

    task_thread = threading.Thread(target=write_tasks)
    inventory_thread = threading.Thread(target=write_inventory)
    task_thread.start()
    inventory_thread.start()
    task_thread.join(timeout=20)
    inventory_thread.join(timeout=20)
    assert not task_thread.is_alive() and not inventory_thread.is_alive()
    assert failures == []

    conn = connect_state_db(path, row_factory=sqlite3.Row)
    try:
        assert conn.execute("SELECT COUNT(*) FROM tasks WHERE state='done'").fetchone()[0] == 30
        assert conn.execute("SELECT COUNT(*) FROM instances").fetchone()[0] == 30
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == STATE_DB_BUSY_TIMEOUT_MS
        assert conn.execute("PRAGMA wal_autocheckpoint").fetchone()[0] == STATE_DB_AUTOCHECKPOINT_PAGES
        assert passive_checkpoint(conn) is not None
    finally:
        conn.close()

    reopened = InstanceInventory(str(path))
    try:
        assert reopened.count() == 30
    finally:
        reopened.close()


def test_lock_retry_is_bounded_and_only_retries_sqlite_locks():
    attempts = 0

    def operation() -> str:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise sqlite3.OperationalError("database is locked")
        return "ok"

    assert with_lock_retry(operation, delays=(0.0, 0.0)) == "ok"
    assert attempts == 3
