from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass


COMMAND_SEPARATOR = "\x1f"


@dataclass
class RunningTask:
    row_id: int
    root: str
    task_key: str
    task_type: str
    entity_id: int | None
    command_str: str
    timeout_sec: int
    attempts: int
    started_at: float
    pid: int
    manual_request_id: int | None = None
    external: bool = False
    stdout_path: str = ""
    stderr_path: str = ""
    # Runtime identity captured when an externally observed process is
    # admitted.  These values are deliberately in-memory: they fence a
    # recycled PID/process-group before a watchdog is allowed to signal it.
    pid_start_time: int | None = None
    process_group_id: int | None = None
    session_id: int | None = None
    # A task can own a live child process while the
    # parent task remains healthy. These fields identify that child without
    # turning it into a second scheduler slot or durable task row.
    parent_task_key: str = ""
    parent_pid: int | None = None
    child_process: bool = False


def running_task_from_row(row: Mapping[str, object]) -> RunningTask:
    return RunningTask(
        row_id=int(row["id"]),
        root=str(row["root"]),
        task_key=str(row["task_key"]),
        task_type=str(row["task_type"]),
        entity_id=int(row["entity_id"]) if row["entity_id"] is not None else None,
        command_str=str(row["command_str"]),
        timeout_sec=int(row["timeout_sec"]),
        attempts=int(row["attempts"]),
        started_at=float(row["started_at"]),
        pid=int(row["pid"]),
        manual_request_id=int(row["manual_request_id"]) if row["manual_request_id"] is not None else None,
    )


def task_key(root: str, task_type: str, entity_id: int | None) -> str:
    entity = "-" if entity_id is None else str(entity_id)
    return f"{root}|{task_type}|{entity}"
