from __future__ import annotations

from collections import deque


def reconcile_full_scan_pending(
    pending: set[int],
    due_ids: list[int],
    *,
    full_scan: bool,
    published_ids: set[int] | None,
) -> list[int]:
    """Keep discovered work until launch or authoritative unpublication."""
    if full_scan:
        pending.update(due_ids)
    if published_ids is not None:
        pending.intersection_update(published_ids)
    return list(dict.fromkeys([*due_ids, *sorted(pending)]))


def reconcile_ring(old_ring: deque[int] | None, ordered_ids: list[int], *, new_to_front: bool = False) -> deque[int]:
    if old_ring is None or not old_ring:
        return deque(ordered_ids)
    old = list(old_ring)
    new_set = set(ordered_ids)
    keep = [x for x in old if x in new_set]
    keep_set = set(keep)
    new_items = [x for x in ordered_ids if x not in keep_set]
    if new_to_front:
        return deque(new_items + keep)
    return deque(keep + new_items)


def mark_ring_entity_executed(ring: deque[int], entity_id: int | None) -> None:
    if entity_id is None or not ring:
        return
    try:
        ring.remove(int(entity_id))
        ring.append(int(entity_id))
    except ValueError:
        return


def advance_ring_after_launch(ring: deque[int], entity_id: int | None, *, remove_on_launch: bool = False) -> None:
    if entity_id is None or not ring:
        return
    if remove_on_launch:
        try:
            ring.remove(int(entity_id))
        except ValueError:
            return
        return
    mark_ring_entity_executed(ring, entity_id)


def unique_positive_ids(ids: list[int] | deque[int] | tuple[int, ...]) -> list[int]:
    out: list[int] = []
    seen: set[int] = set()
    for raw in ids:
        try:
            value = int(raw)
        except Exception:
            continue
        if value <= 0 or value in seen:
            continue
        seen.add(value)
        out.append(value)
    return out


def move_ring_entities_to_front(ring: deque[int], entity_ids: list[int]) -> None:
    if not ring or not entity_ids:
        return
    ordered = list(ring)
    present = set(ordered)
    front = [eid for eid in dict.fromkeys(entity_ids) if eid in present]
    if not front:
        return
    front_set = set(front)
    ring.clear()
    ring.extend(front + [eid for eid in ordered if eid not in front_set])
