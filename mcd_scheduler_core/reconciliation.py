"""Reconcile durable task rows and in-memory process ownership."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import logging
import subprocess
import time
from typing import Literal, Protocol

from mcd_scheduler_core.model import RunningTask, running_task_from_row


RECONCILIATION_RECEIPT_KEY = "scheduler_reconciliation_last_receipt"


class ReconciliationStore(Protocol):
    def running_rows(self) -> list[dict[str, object]]: ...

    def finish(self, row_id: int, state: str, rc: int | None, note: str | None) -> None: ...

    def put_runtime_sync(self, key: str, payload: dict[str, object]) -> None: ...


@dataclass(frozen=True)
class TaskObservation:
    state: Literal["supervised", "live", "deferred", "owned_exit", "lost_pid", "lost_cmd"]
    note: str = ""


def reconcile_tasks(
    *,
    store: ReconciliationStore,
    running: dict[str, RunningTask],
    popens: dict[str, subprocess.Popen[bytes]],
    observe: Callable[[RunningTask], TaskObservation],
    prepare_loss: Callable[[RunningTask, str], None],
    record_loss: Callable[[RunningTask, str, str], None],
    shadow_replaced: int = 0,
) -> dict[str, int]:
    rows = store.running_rows()
    stats = {
        "tracked_total": len(rows), "kept": 0, "adopted": 0, "lost_pid": 0, "lost_cmd": 0,
        "duplicate": 0, "shadow_replaced": shadow_replaced, "detached_memory": 0,
    }
    row_keys = {str(row.get("task_key") or "") for row in rows if str(row.get("task_key") or "")}

    def detach(task: RunningTask) -> None:
        current = running.get(task.task_key)
        if current is not None and (
            int(getattr(current, "row_id", 0) or 0) == task.row_id
            and int(getattr(current, "pid", 0) or 0) == task.pid
        ):
            running.pop(task.task_key, None)
            stats["detached_memory"] += 1
        proc = popens.get(task.task_key)
        if proc is not None and int(getattr(proc, "pid", 0) or 0) == task.pid:
            popens.pop(task.task_key, None)

    def adopt(task: RunningTask) -> None:
        running[task.task_key] = task
        proc = popens.get(task.task_key)
        if proc is not None and proc.pid != task.pid:
            popens.pop(task.task_key, None)
        stats["adopted"] += 1

    for key, current in list(running.items()):
        if str(key) not in row_keys and int(getattr(current, "row_id", 0) or 0) > 0:
            detach(current)

    valid: dict[str, RunningTask] = {}
    for row in rows:
        task = running_task_from_row(row)
        observation = observe(task)
        if observation.state == "supervised":
            stats["kept"] += 1
            continue
        if observation.state in {"lost_pid", "lost_cmd"}:
            reason = "pid_missing" if observation.state == "lost_pid" else "pid_command_mismatch"
            prepare_loss(task, observation.note)
            store.finish(task.row_id, state="lost", rc=None, note=observation.note)
            record_loss(task, observation.note, reason)
            detach(task)
            stats[observation.state] += 1
            continue
        if observation.state == "deferred":
            stats["deferred_liveness"] = stats.get("deferred_liveness", 0) + 1
            valid[task.task_key] = task
            continue

        # A provider may reserve the exit result for an independent owner.
        if observation.state == "owned_exit":
            valid[task.task_key] = task
            continue
        previous = valid.get(task.task_key)
        if previous is None:
            valid[task.task_key] = task
            continue
        current = running.get(task.task_key)
        if current is not None and task.pid == current.pid:
            winner = task
        elif current is not None and previous.pid == current.pid:
            winner = previous
        else:
            winner = task if (task.started_at, task.row_id) >= (previous.started_at, previous.row_id) else previous
        loser = previous if winner is task else task
        store.finish(loser.row_id, state="lost", rc=None, note="duplicate_task_key")
        stats["duplicate"] += 1
        valid[task.task_key] = winner

    for key, task in valid.items():
        current = running.get(key)
        if (
            current is None or current.row_id != task.row_id or current.pid != task.pid
            or current.attempts != task.attempts or abs(current.started_at - task.started_at) > 0.001
        ):
            adopt(task)
        else:
            stats["kept"] += 1
    return stats


def write_reconciliation_receipt(
    store: ReconciliationStore,
    task: RunningTask,
    *,
    state: str,
    reason: str,
    note: str,
    evidence: Mapping[str, object] | None = None,
) -> None:
    """Persist an auditable stale/recovered terminal result.

    ``tasks.state`` keeps the historical scheduler states (``lost`` or
    ``done``) for consumers that depend on them. The receipt is the explicit
    reconciliation contract: it distinguishes stale release from successful
    recovery and records the independent evidence for the transition.
    """

    def _json_safe(value: object) -> object:
        if value is None or isinstance(value, (bool, int, float, str)):
            return value
        if isinstance(value, Mapping):
            return {str(key): _json_safe(item) for key, item in value.items()}
        if isinstance(value, (list, tuple, set, frozenset)):
            return [_json_safe(item) for item in value]
        return repr(value)

    age_sec = max(0.0, time.time() - float(task.started_at or time.time()))
    evidence_payload: dict[str, object] = {
        "pid_alive": False,
        "pid_start_identity": "missing",
        "age_sec": age_sec,
    }
    if isinstance(evidence, Mapping):
        safe = _json_safe(evidence)
        if isinstance(safe, Mapping):
            evidence_payload.update(safe)
    payload = {
        "schema": "mcd-scheduler-reconciliation-receipt-v1",
        "updated_at": time.time(),
        "state": str(state),
        "outcome": str(state),
        "reason": str(reason),
        "note": str(note),
        "task_id": int(task.row_id),
        "task_key": str(task.task_key),
        "root": str(task.root),
        "task_type": str(task.task_type),
        "entity_id": task.entity_id,
        "pid": int(task.pid),
        "parent_task_key": str(getattr(task, "parent_task_key", "") or ""),
        "parent_pid": getattr(task, "parent_pid", None),
        "child_process": bool(getattr(task, "child_process", False)),
        "age_sec": age_sec,
        "pid_alive": bool(evidence_payload.get("pid_alive")),
        "command": str(task.command_str),
        "evidence": evidence_payload,
    }
    try:
        store.put_runtime_sync(RECONCILIATION_RECEIPT_KEY, payload)
    except Exception:
        logging.debug("scheduler reconciliation receipt write failed", exc_info=True)
