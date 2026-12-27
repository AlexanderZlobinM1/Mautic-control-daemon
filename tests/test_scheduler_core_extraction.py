from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
from threading import Barrier

import pytest

from mcd_agent.daemon import RunningTask, TaskStore
from mcd_scheduler_core import sqlite_lifecycle
from mcd_scheduler_core.dispatch import PriorityTaskRegistry, dispatch_manual_request
from mcd_scheduler_core.model import RunningTask as CoreRunningTask
from mcd_scheduler_core import runtime
from mcd_scheduler_core.store import SQLiteTaskStore
from mcd_scheduler_core.watchdog import confirm_stall, observe_progress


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


def test_provider_core_queue_is_visible_to_compatibility_dispatch(tmp_path: Path):
    path = str(tmp_path / "state.db")
    fields = {
        "root": "/fixture", "task_type": "opaque-operation", "entity_id": None,
        "command_str": "one\x1ftwo", "timeout_sec": 30, "subject_id": "uid", "request_key": "exact-request",
    }
    with closing(SQLiteTaskStore(path)) as core:
        request = core.enqueue_bound_request(**fields)
    with closing(TaskStore(path)) as legacy:
        assert [row["id"] for row in legacy.pending_manual_requests("/fixture")] == [request]
        legacy.mark_manual_request_launched(request, "opaque-task")
    with closing(SQLiteTaskStore(path)) as core:
        assert core.enqueue_bound_request(**fields) == request
        assert core.get_manual_request_status(request) == "launched"
        assert not core.cancel_manual_request(request, "cancel")
        core.finish_manual_request(request, "done")
    with closing(TaskStore(path)) as legacy:
        assert legacy.get_manual_request_status(request) == "done"


def test_core_manual_queue_retains_pending_request_while_provider_lane_is_busy(tmp_path: Path):
    with closing(SQLiteTaskStore(str(tmp_path / "state.db"))) as store:
        request = store.enqueue_bound_request(
            root="/fixture", task_type="opaque-operation", entity_id=None, command_str="command",
            timeout_sec=30, subject_id="uid", request_key="busy-request",
        )
        released = []
        callbacks = {
            "store": store, "running": {}, "root": "/fixture", "request_id": request,
            "task_key": "opaque-task", "release_claim": lambda: released.append(request),
        }
        result = dispatch_manual_request(**callbacks, launch=lambda: False, shared_lane_busy=lambda: True)
        assert result == "pending"
        assert store.get_manual_request_status(request) == "pending"
        result = dispatch_manual_request(**callbacks, launch=lambda: True, shared_lane_busy=lambda: False)
        assert result == "launched"
        assert store.get_manual_request_status(request) == "launched"
        assert released == [request]


def test_priority_registry_reserves_one_worker_per_lane_and_releases_a_busy_lock():
    registry = PriorityTaskRegistry()
    start = Barrier(2)

    def reserve(key: str, *, lane: str = "ordinary", now: float = 100.0) -> bool:
        return registry.reserve(
            key=key, root="/fixture", task_type="opaque-operation", lane=lane,
            now=now, interval=60, max_parallel=1, admit=lambda: True,
        )

    def race(key: str) -> bool:
        start.wait(timeout=5)
        return reserve(key)

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(race, ("first", "second"))) == [False, True]
    winner, = registry.active_items()
    assert reserve("separate", lane="expedited")
    registry.release(winner[0], lock_busy=True)
    assert reserve(winner[0], now=101.0)
    registry.release(winner[0], finished_at=102.0)
    assert not reserve(winner[0], now=103.0)


def test_watchdog_initial_sample_preserves_old_progress_and_later_motion_clears_grace():
    state = {}
    assert observe_progress(state, {"cpu": 4}, now=100, started_at=10, first_sample_renews=False) == 10
    assert confirm_stall(state, now=100, grace=5) == "observed"
    assert observe_progress(state, {"cpu": 4}, now=103, started_at=10, first_sample_renews=False) == 10
    assert confirm_stall(state, now=103, grace=5) == "waiting"
    assert observe_progress(state, {"cpu": 5}, now=104, started_at=10, first_sample_renews=False) == 104
    assert "stall_observed_at" not in state
    assert confirm_stall(state, now=110, grace=5) == "observed"
    assert confirm_stall(state, now=116, grace=5) == "confirmed"


def test_core_refuses_missing_or_ambiguous_installed_provider(monkeypatch):
    for matches in ((), (object(), object())):
        monkeypatch.setattr(runtime, "entry_points", lambda **kwargs: matches)
        with pytest.raises(SystemExit) as exc:
            runtime.main(["--provider", "mautic", "--check-provider"])
        assert exc.value.code == 2
