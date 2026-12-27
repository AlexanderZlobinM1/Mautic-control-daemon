"""Durable handoff from a just-spawned process to the scheduler."""

from __future__ import annotations

from collections.abc import Callable, MutableMapping
import subprocess
from typing import Protocol

from mcd_scheduler_core.model import RunningTask


class AttemptStore(Protocol):
    def add_running(self, task: RunningTask) -> int: ...


def register_attempt(
    *, store: AttemptStore, task: RunningTask, process: subprocess.Popen[bytes],
    running: MutableMapping[str, RunningTask], popens: MutableMapping[str, subprocess.Popen[bytes]] | None,
    on_persisted: Callable[[RunningTask], None], on_admitted: Callable[[RunningTask], None] | None = None,
) -> None:
    """Publish the durable row before exposing the attempt to the monitor."""
    task.row_id = store.add_running(task)
    on_persisted(task)
    running[task.task_key] = task
    if on_admitted is not None:
        on_admitted(task)
    if popens is not None:
        popens[task.task_key] = process


def retry_available(attempts: int, maximum: int) -> bool:
    return maximum <= 0 or attempts < maximum
