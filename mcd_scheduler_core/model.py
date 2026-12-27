from __future__ import annotations

from dataclasses import dataclass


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
