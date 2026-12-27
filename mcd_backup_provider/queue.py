"""Run ordinary backups through one persistent FIFO in the shared TaskStore."""

from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import asdict
import fcntl
import json
import os
from pathlib import Path
from uuid import uuid4

from mcd_agent.config import AgentConfig
from mcd_agent.source_operation import source_operation_lease
from mcd_backup_provider.backup import BackupResult, backup_run
from mcd_scheduler_core.store import SQLiteTaskStore


_LANE = "@host-backup"
_TASK = "backup-run"


def run_queued_backup(config: AgentConfig, root: str | None, *, prune_retention: bool = True) -> BackupResult:
    payload = json.dumps({"root": root, "prune_retention": prune_retention}, sort_keys=True)
    state_db = Path(config.state_db_path).resolve()
    with closing(SQLiteTaskStore(str(state_db))) as store:
        request_id = store.enqueue_bound_request(
            root=_LANE, task_type=_TASK, entity_id=None, command_str=payload,
            timeout_sec=0, subject_id=_LANE, request_key=f"{_TASK}:{uuid4().hex}",
        )
        with _lease(state_db):
            _drain(store, config, through=request_id)
            outcome = store.manual_request_outcome(request_id)
    if outcome is None:
        return BackupResult(False, "backup_request_missing", config.state_db_path)
    _status, note = outcome
    if note and note.startswith("{"):
        return BackupResult(**json.loads(note))
    return BackupResult(False, note or "backup_request_failed", config.state_db_path)


def backup_queue_pending(store: SQLiteTaskStore) -> bool:
    return store.has_serial_work(_LANE, _TASK)


def recover_backup_queue(config: AgentConfig) -> None:
    """Drain unstarted requests after a restart without replaying an unknown outcome."""
    state_db = Path(config.state_db_path).resolve()
    with closing(SQLiteTaskStore(str(state_db))) as store, _lease(state_db, blocking=False) as acquired:
        if acquired:
            _drain(store, config)


@contextmanager
def _lease(state_db: Path, *, blocking: bool = True):
    lease_path = state_db.with_name(state_db.name + ".backup-lane.lock")
    fd = os.open(lease_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


def _drain(store: SQLiteTaskStore, config: AgentConfig, *, through: int | None = None) -> None:
    while through is None or store.get_manual_request_status(through) in {"pending", "launched"}:
        # Leave the request pending while the separate updater owns activation.
        with source_operation_lease(config):
            request = store.claim_serial_request(_LANE, _TASK)
            if request is None:
                return
            try:
                arguments = json.loads(request["command_str"])
                result = backup_run(config, arguments["root"], prune_retention=arguments["prune_retention"])
            except Exception as exc:
                result = BackupResult(False, str(exc), config.state_db_path)
            store.finish_manual_request(request["id"], "done" if result.ok else "failed", json.dumps(asdict(result)))
