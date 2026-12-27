"""Shared ordering and in-memory registry mechanics for dispatcher lanes."""

from collections.abc import Iterable

from mcd_scheduler_core.model import RunningTask


class RunningRegistry(dict[str, RunningTask]):
    """Use snapshots when iterating across concurrently active dispatchers."""

    def values(self):  # type: ignore[override]
        return list(super().values())

    def items(self):  # type: ignore[override]
        return list(super().items())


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
