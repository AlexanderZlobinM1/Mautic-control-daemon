"""Shared ordering and in-memory registry mechanics for dispatcher lanes."""

from collections.abc import Callable, Iterable, Mapping
from threading import RLock
from typing import Literal, Protocol

from mcd_scheduler_core.model import RunningTask, task_key


class RunningRegistry(dict[str, RunningTask]):
    """Use snapshots when iterating across concurrently active dispatchers."""

    def values(self):  # type: ignore[override]
        return list(super().values())

    def items(self):  # type: ignore[override]
        return list(super().items())


class PriorityTaskRegistry:
    """Reserve workers by opaque task and lane, independently of provider policy."""

    def __init__(self) -> None:
        self._active: dict[str, tuple[str, str, str]] = {}
        self._last_started: dict[str, float] = {}
        self._last_finished: dict[str, float] = {}
        self._guard = RLock()

    def is_active(self, root: str, task_type: str, entity_id: int) -> bool:
        with self._guard:
            return task_key(root, task_type, entity_id) in self._active

    def has_active_task_type(self, task_type: str) -> bool:
        return bool(self.active_count(task_types={task_type}))

    def active_count(self, root: str | None = None, task_types: set[str] | None = None) -> int:
        with self._guard:
            return sum(
                1
                for active_root, active_type, _ in self._active.values()
                if (root is None or active_root == root)
                and (task_types is None or active_type in task_types)
            )

    def active_items(self, task_types: set[str] | None = None) -> list[tuple[str, str, str, str]]:
        with self._guard:
            return [
                (key, root, task_type, lane)
                for key, (root, task_type, lane) in self._active.items()
                if task_types is None or task_type in task_types
            ]

    def last_started(self, root: str, task_type: str, entity_id: int) -> float:
        with self._guard:
            return float(self._last_started.get(task_key(root, task_type, entity_id), 0.0) or 0.0)

    def last_finished(self, root: str, task_type: str, entity_id: int) -> float:
        with self._guard:
            return float(self._last_finished.get(task_key(root, task_type, entity_id), 0.0) or 0.0)

    def reserve(
        self, *, key: str, root: str, task_type: str, lane: str, now: float,
        interval: int, max_parallel: int, admit: Callable[[], bool],
    ) -> bool:
        with self._guard:
            previous = self._last_started.get(key, 0.0)
            if key in self._active or (previous > 0 and now - previous < interval):
                return False
            active_for_lane = sum(
                1 for active_root, _, active_lane in self._active.values()
                if active_root == root and active_lane == lane
            )
            if active_for_lane >= max_parallel or not admit():
                return False
            self._active[key] = (root, task_type, lane)
            self._last_started[key] = now
            return True

    def release(self, key: str, *, finished_at: float | None = None, lock_busy: bool = False) -> None:
        with self._guard:
            self._active.pop(key, None)
            if finished_at is not None:
                self._last_finished[key] = finished_at
            elif lock_busy:
                self._last_started.pop(key, None)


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
