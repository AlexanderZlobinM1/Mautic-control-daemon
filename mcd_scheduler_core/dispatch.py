"""Shared ordering and in-memory registry mechanics for dispatcher lanes."""

from collections.abc import Callable, Iterable, Mapping
from typing import Literal, Protocol

from mcd_scheduler_core.model import RunningTask


class RunningRegistry(dict[str, RunningTask]):
    """Use snapshots when iterating across concurrently active dispatchers."""

    def values(self):  # type: ignore[override]
        return list(super().values())

    def items(self):  # type: ignore[override]
        return list(super().items())


class ManualRequestStore(Protocol):
    def mark_manual_request_launched(self, req_id: int, task_key: str) -> None: ...

    def finish_manual_request(self, req_id: int, status: str, note: str | None = None) -> None: ...


def dispatch_manual_request(
    *, store: ManualRequestStore, running: Mapping[str, RunningTask], root: str,
    request_id: int, task_key: str, launch: Callable[[], bool], release_claim: Callable[[], None],
    shared_lane_busy: Callable[[], bool],
) -> Literal["launched", "pending", "skipped"]:
    """Apply the local FIFO and durable outcome to a provider's prepared task."""
    try:
        launched = launch()
    except Exception:
        release_claim()
        raise
    if launched:
        store.mark_manual_request_launched(request_id, task_key)
        return "launched"

    release_claim()
    shared_busy = shared_lane_busy()
    root_busy = any(task.root == root and task.manual_request_id is not None for task in running.values())
    if shared_busy or root_busy:
        return "pending"
    store.finish_manual_request(request_id, "skipped", "admission_rejected")
    return "skipped"


def round_robin_order(ready_roots: Iterable[object], worker_slots: int, *, cursor: int = 0) -> list[str]:
    """Give each ready root one slot before repeating any root."""
    roots = list(dict.fromkeys(str(root).strip() for root in ready_roots if str(root).strip()))
    if not roots:
        return []
    start = int(cursor or 0) % len(roots)
    rotated = roots[start:] + roots[:start]
    return [rotated[index % len(rotated)] for index in range(max(1, int(worker_slots or 1)))]


def available_slots(limit: int, active: int, *, emergency_reserve: int = 0, reserved_turn: bool = False) -> int:
    """Apply a soft emergency reserve and a separate pending-owner slot."""
    effective_limit = limit - min(max(0, limit - 1), max(0, emergency_reserve))
    return max(0, effective_limit - active - int(reserved_turn))
