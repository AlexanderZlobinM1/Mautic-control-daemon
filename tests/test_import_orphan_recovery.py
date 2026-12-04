"""Import recovery runs against disposable MariaDB/MySQL when explicitly enabled."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pymysql
import pytest

from mcd_agent import daemon
from mcd_agent.db import MauticDB
from mcd_agent.models import DBConfig
import test_import_liveness


@pytest.fixture
def database(tmp_path):
    port = os.environ.get("MCD_IMPORT_RECOVERY_TEST_PORT")
    if not port:
        pytest.skip("Set MCD_IMPORT_RECOVERY_TEST_PORT for a disposable database")
    name = "mcd_import_test_" + uuid4().hex
    settings = dict(host="127.0.0.1", port=int(port), user="root", password="",
                    autocommit=True, cursorclass=pymysql.cursors.DictCursor)
    with pymysql.connect(**settings) as conn:
        with conn.cursor() as cur:
            cur.execute("CREATE DATABASE " + name)
    def connect():
        return pymysql.connect(**settings, database=name)
    try:
        with connect() as conn:
            with conn.cursor() as cur:
                cur.execute("""CREATE TABLE imports (
                    id INT PRIMARY KEY, is_published INT DEFAULT 1, status INT,
                    file VARCHAR(255), dir TEXT, line_count INT DEFAULT 541,
                    properties JSON, inserted_count INT DEFAULT 0,
                    updated_count INT DEFAULT 500, ignored_count INT DEFAULT 0,
                    date_added DATETIME, date_modified DATETIME,
                    date_started DATETIME, date_ended DATETIME
                ) ENGINE=InnoDB""")
        root = tmp_path.resolve() / "instance"
        directory = root / "var" / "import"
        directory.mkdir(parents=True)
        (root / "bin").mkdir()
        (root / "bin/console").write_text("#!/usr/bin/env php\n")
        db = MauticDB(DBConfig("127.0.0.1", int(port), name, "root", "", ""))
        db._connect = connect
        yield db, root, connect
    finally:
        with pymysql.connect(**settings) as conn:
            with conn.cursor() as cur:
                cur.execute("DROP DATABASE " + name)


def insert(connect, root, *, entity=79, status=6, age=10800, file=True, **changes):
    old = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=age)
    row = dict(id=entity, status=status, dir=str(root / "var/tmp/imports"),
               file=f"{entity}.csv", properties=json.dumps({"line": 501}),
               date_added=old, date_modified=old, date_started=old, date_ended=None)
    row.update(changes)
    if file:
        path = Path(row["dir"]) / row["file"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("CSV fixture")
    with connect() as conn:
        with conn.cursor() as cur:
            fields = ",".join(row)
            values = ",".join(["%s"] * len(row))
            cur.execute(f"INSERT INTO imports ({fields}) VALUES ({values})", tuple(row.values()))


def rows(connect):
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM imports ORDER BY id")
            return cur.fetchall()


def test_stale_manual_missing_csv_releases_monitor_and_admits_queue(database):
    db, root, connect = database
    insert(connect, root, file=False)
    insert(connect, root, entity=128, status=1, age=0, updated_count=0)
    before = rows(connect)
    assert daemon._classify_import_monitor_row(before[0])[0] == "running"
    now = datetime.now(timezone.utc)
    context = {"now_utc": now.strftime("%Y-%m-%d %H:%M:%S"),
               "import_pending_cutoff_utc": (now - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")}
    monitor = daemon._fetch_import_monitor_snapshot(db, str(root), context)
    assert monitor["running"] == [79] and monitor["queued"] == [128]
    store = daemon.TaskStore(str(root / "state.db"))
    try:
        daemon._merge_persisted_import_monitor_cycle(
            store=store, root=str(root), import_monitor=monitor, now_ts=time.time())
    finally:
        store.close()
    assert daemon._recover_orphaned_imports_if_safe(db, str(root), {}) == 1
    after = rows(connect)
    assert after[0]["status"] == 4 and after[0]["date_ended"] is not None
    assert daemon._classify_import_monitor_row(after[0]) == ("done", "", "error")
    assert after[0]["updated_count"] == 500
    assert after[0]["properties"] == before[0]["properties"]
    assert after[1] == before[1]
    monitor = daemon._fetch_import_monitor_snapshot(db, str(root), context)
    assert monitor["running"] == [] and monitor["queued"] == [128]
    assert monitor["item_statuses"]["79"] == "error"
    store = daemon.TaskStore(str(root / "state.db"))
    try:
        daemon._merge_persisted_import_monitor_cycle(
            store=store, root=str(root), import_monitor=monitor, now_ts=time.time())
        cycle = store.get_runtime_sync(daemon._scheduler_monitor_plan_key(str(root)))["cycles"][0]
        assert cycle["running"] == [] and cycle["queued"] == [128]
    finally:
        store.close()
    pending = db.fetch_count("SELECT COUNT(*) AS cnt FROM imports WHERE status IN (1,7)")
    assert pending == 1
    with patch.object(daemon, "_submit_if_slot", return_value=True) as submit:
        assert daemon._submit_import_if_segment_slot(
            config=test_import_liveness.ImportLivenessMatrixTests._config(), store=SimpleNamespace(),
            running={}, popens={}, root=str(root), cluster_import_allowed=True,
            import_pending_count=pending, segment_slot_limit=4, now_ts=time.time(),
            sql_db_running_count=len(monitor["running"]),
        )
    submit.assert_called_once()
    assert db.recover_orphaned_imports(str(root / "var/import")) == 0


@pytest.mark.parametrize("status", [2, 6])
def test_existing_legacy_csv_requeues_with_original_progress(database, status):
    db, root, connect = database
    insert(connect, root, status=status)
    before = rows(connect)[0]
    path = Path(before["dir"]) / before["file"]
    assert db.recover_orphaned_imports(str(root / "var/import")) == 1
    after = rows(connect)[0]
    assert after["status"] == 7 and after["date_ended"] is None
    for field in ("properties", "file", "dir", "line_count", "updated_count", "inserted_count", "ignored_count"):
        assert after[field] == before[field]
    assert path.read_text() == "CSV fixture"


def test_live_external_import_is_never_recovered(database):
    db, root, connect = database
    insert(connect, root)
    before = rows(connect)
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)",
                              str(root / "bin/console"), "mautic:import"])
    try:
        assert daemon._root_has_live_import_process({}, str(root))
        assert daemon._recover_orphaned_imports_if_safe(db, str(root), {}) == 0
        assert rows(connect) == before
    finally:
        child.terminate()
        child.wait(timeout=5)


def test_recent_or_terminal_or_unpublished_imports_are_unchanged(database):
    db, root, connect = database
    insert(connect, root, entity=1, status=6, age=300)
    insert(connect, root, entity=2, status=2, age=0)
    insert(connect, root, entity=3, date_ended=datetime.now(timezone.utc).replace(tzinfo=None))
    insert(connect, root, entity=4, is_published=0)
    insert(connect, root, entity=5, properties=json.dumps({"line": 541}))
    before = rows(connect)
    assert db.recover_orphaned_imports(str(root / "var/import")) == 0
    assert rows(connect) == before


def test_progress_during_recovery_cannot_be_overwritten(database):
    db, root, connect = database
    insert(connect, root)
    class Cursor:
        def __init__(self, cur):
            self.cur = cur
        def __getattr__(self, attr):
            return getattr(self.cur, attr)
        def execute(self, query, values):
            if query.strip().startswith("UPDATE"):
                with connect() as concurrent:
                    with concurrent.cursor() as other:
                        other.execute("UPDATE imports SET properties=%s WHERE id=79", ('{"line":502}',))
            return self.cur.execute(query, values)
    class Connection:
        def __init__(self, conn):
            self.conn = conn
        @contextmanager
        def cursor(self):
            with self.conn.cursor() as cur:
                yield Cursor(cur)
    @contextmanager
    def racing_connection():
        with connect() as conn:
            yield Connection(conn)
    db._connect = racing_connection
    assert db.recover_orphaned_imports(str(root / "var/import")) == 0
    row = rows(connect)[0]
    assert row["status"] == 6 and json.loads(row["properties"])["line"] == 502


def test_null_modified_date_uses_original_start_date(database):
    db, root, connect = database
    insert(connect, root, date_modified=None)
    assert db.recover_orphaned_imports(str(root / "var/import")) == 1
    assert rows(connect)[0]["status"] == 7


def test_import_file_outside_instance_is_not_reclassified(database, tmp_path):
    db, root, connect = database
    insert(connect, root, file=False, dir=str(tmp_path / "outside"))
    before = rows(connect)
    assert db.recover_orphaned_imports(str(root / "var/import")) == 0
    assert rows(connect) == before


def test_root_local_observer_recovers_before_publishing_import_state(database):
    """Execute the daemon's normal observer, including its recovery call."""
    import ast
    import inspect

    db, root, connect = database
    insert(connect, root, file=False)
    insert(connect, root, entity=128, status=1, age=0, updated_count=0)
    node = next(n for n in ast.walk(ast.parse(inspect.getsource(daemon)))
                if isinstance(n, ast.FunctionDef) and n.name == "_observe_root")
    config = test_import_liveness.ImportLivenessMatrixTests._config()
    config.sql_import_pending_count = "SELECT COUNT(*) AS cnt FROM {prefix}imports WHERE status IN (1,7)"
    namespace = dict(vars(daemon))
    namespace.update(
        config=config, store=SimpleNamespace(), running={},
        MauticDB=lambda _: db, cluster_route_allows=lambda *_: True,
        _ensure_import_pending_cutoff_utc=lambda *_: "2020-01-01 00:00:00",
    )
    exec(compile(ast.Module(body=[node], type_ignores=[]), "<root-local-observer>", "exec"), namespace)
    inst = SimpleNamespace(root=str(root), db=db.cfg, mautic_timezone="UTC", mautic_major=6)
    result = namespace["_observe_root"](inst, None)
    assert rows(connect)[0]["status"] == 4
    assert result["import_pending"] == 1
    assert result["import_monitor"]["running"] == []
    assert result["import_monitor"]["queued"] == [128]
