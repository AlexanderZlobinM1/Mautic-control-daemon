from pathlib import Path
import sqlite3
from contextlib import closing

import pytest

from mcd_agent.daemon import RunningTask, TaskStore
from mcd_scheduler_core import sqlite_lifecycle
from mcd_scheduler_core.model import RunningTask as CoreRunningTask


def test_core_and_compatibility_scheduler_share_the_existing_rows(tmp_path: Path):
    path = tmp_path / "state.db"
    assert RunningTask is CoreRunningTask
    with closing(sqlite3.connect(path)) as conn:
        sqlite_lifecycle.initialize(conn)
        input_fields = {
            "root": "/fixture", "task_type": "opaque-operation", "entity_id": 4,
            "command_str": "one\x1ftwo", "timeout_sec": 60, "subject_id": "subject-uid",
            "request_key": "durable-key", "requested_at": 1.0,
        }
        req = sqlite_lifecycle.enqueue_bound(conn, **input_fields)
        assert sqlite_lifecycle.enqueue_bound(conn, **input_fields) == req
        with pytest.raises(ValueError, match="manual_request_binding_mismatch"):
            sqlite_lifecycle.enqueue_bound(conn, **{**input_fields, "command_str": "changed"})
        task = CoreRunningTask(
            row_id=0, root="/fixture", task_key="task-key", task_type="opaque-operation",
            entity_id=4, command_str=input_fields["command_str"], timeout_sec=60,
            attempts=1, started_at=2.0, pid=123, manual_request_id=req,
        )
        task_id = sqlite_lifecycle.add_running(conn, task)
    with closing(TaskStore(str(path))) as compat:
        assert compat.running_rows()[0]["id"] == task_id
        compat.mark_manual_request_launched(req, "task-key")
        compat.finish(task_id, "done", 0, None)
        compat.finish_manual_request(req, "done")
    with closing(sqlite3.connect(path)) as conn:
        assert sqlite_lifecycle.read_bound(conn, input_fields["request_key"])["status"] == "done"
        assert conn.execute("SELECT state,rc FROM tasks WHERE id=?", (task_id,)).fetchone() == ("done", 0)
