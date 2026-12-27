from contextlib import closing
import json
from threading import Event, Thread
from types import SimpleNamespace

from mcd_backup_provider import queue
from mcd_backup_provider.backup import BackupResult
from mcd_scheduler_core.store import SQLiteTaskStore


def test_scheduled_and_manual_backups_share_serial_fifo(tmp_path, monkeypatch):
    config = SimpleNamespace(state_db_path=str(tmp_path / "state.db"))
    started = Event()
    finish = Event()
    calls = []
    results = {}

    def run(_config, root, *, prune_retention):
        calls.append((root, prune_retention))
        if root is None:
            started.set()
            assert finish.wait(3)
        return BackupResult(True, "backup completed", config.state_db_path, bytes_written=8)

    monkeypatch.setattr(queue, "backup_run", run)
    scheduled = Thread(target=lambda: results.update(scheduled=queue.run_queued_backup(config, None)))
    manual = Thread(target=lambda: results.update(manual=queue.run_queued_backup(config, "/site", prune_retention=False)))
    scheduled.start()
    assert started.wait(3)
    manual.start()
    with closing(SQLiteTaskStore(config.state_db_path)) as store:
        main_request = store.enqueue_bound_request(
            root="/site", task_type="segments", entity_id=1, command_str="local",
            timeout_sec=60, subject_id="fixture", request_key="ordinary-work",
        )
        assert store.get_manual_request_status(main_request) == "pending"
    finish.set()
    scheduled.join(3)
    manual.join(3)
    assert calls == [(None, True), ("/site", False)]
    assert results["manual"].bytes_written == results["scheduled"].bytes_written == 8


def test_recovery_keeps_unknown_result_and_drains_pending(tmp_path, monkeypatch):
    config = SimpleNamespace(state_db_path=str(tmp_path / "state.db"))
    calls = []
    monkeypatch.setattr(queue, "backup_run", lambda _cfg, root, **_kw: (
        calls.append(root) or BackupResult(True, "done", config.state_db_path)
    ))

    with closing(SQLiteTaskStore(config.state_db_path)) as store:
        requests = [store.enqueue_bound_request(
            root=queue._LANE, task_type=queue._TASK, entity_id=None,
            command_str=json.dumps({"root": root, "prune_retention": True}),
            timeout_sec=0, subject_id=queue._LANE, request_key=root,
        ) for root in ("/lost", "/waiting")]
        store.claim_serial_request(queue._LANE, queue._TASK)
    queue.recover_backup_queue(config)

    with closing(SQLiteTaskStore(config.state_db_path)) as store:
        assert store.manual_request_outcome(requests[0]) == ("failed", "execution_outcome_unknown")
        assert store.get_manual_request_status(requests[1]) == "done"
        assert not queue.backup_queue_pending(store)
    assert calls == ["/waiting"]
