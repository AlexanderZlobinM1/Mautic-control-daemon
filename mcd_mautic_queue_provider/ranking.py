"""Mautic entity ranking, lane plans and retry policy."""

from __future__ import annotations

from collections import deque
from typing import Protocol

from mcd_scheduler_core.model import RunningTask
from mcd_scheduler_core.rings import reconcile_ring as _reconcile_ring


class RetryConfig(Protocol):
    task_retry_max: int


_SEGMENT_STALE_PRIORITY_SEC = 24 * 3600


_CAMPAIGN_TRIGGER_AUTOMATIC_RETRY_CAP = 2


def _extract_int(row: dict[str, object], key: str) -> int | None:
    value = row.get(key)
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _segment_weights(
    ids: list[int],
    weight_rows: list[dict[str, object]],
    whitelist: set[int],
    now_ts: int,
) -> dict[int, float]:
    by_id: dict[int, dict[str, object]] = {}
    for row in weight_rows:
        rid = _extract_int(row, "id")
        if rid is not None:
            by_id[rid] = row

    weights: dict[int, float] = {}
    for sid in ids:
        row = by_id.get(sid, {})
        created_ts = _extract_int(row, "created_ts")
        modified_ts = _extract_int(row, "modified_ts")
        built_ts = _extract_int(row, "built_ts")
        recent_activity = _extract_int(row, "recent_activity")
        w = 0.0
        if created_ts is not None:
            created_age_h = max(0.0, (now_ts - created_ts) / 3600.0)
            w += max(0.0, 400.0 - created_age_h)
        if built_ts is None:
            w += 80.0
        else:
            staleness_h = max(0.0, (now_ts - built_ts) / 3600.0)
            w += min(40.0, staleness_h)

        if modified_ts is not None and (built_ts is None or modified_ts > built_ts):
            w += 120.0
        if recent_activity is not None and recent_activity > 0:
            w += min(600.0, float(recent_activity) * 2.0)

        if sid in whitelist:
            w += 1000.0

        weights[sid] = w
    return weights


def _campaign_weights(
    ids: list[int],
    weight_rows: list[dict[str, object]],
    whitelist: set[int],
    now_ts: int,
) -> dict[int, float]:
    by_id: dict[int, dict[str, object]] = {}
    for row in weight_rows:
        rid = _extract_int(row, "id")
        if rid is not None:
            by_id[rid] = row

    out: dict[int, float] = {}
    for cid in ids:
        row = by_id.get(cid, {})
        publish_ts = _extract_int(row, "publish_ts")
        pending_cnt = _extract_int(row, "pending_cnt")
        recent_activity = _extract_int(row, "recent_activity")
        if publish_ts is None:
            w = 0.0
        else:
            age_h = max(0.0, (now_ts - publish_ts) / 3600.0)
            w = max(0.0, 500.0 - (age_h * 2.0))
        if pending_cnt is not None and pending_cnt > 0:
            w += min(800.0, float(pending_cnt) * 0.5)
        if recent_activity is not None and recent_activity > 0:
            w += min(600.0, float(recent_activity) * 2.0)
        if cid in whitelist:
            w += 1000.0
        out[cid] = w
    return out


def _latest_campaign_ids(weight_rows: list[dict[str, object]], count: int) -> list[int]:
    if count <= 0:
        return []
    pairs: list[tuple[int, int]] = []
    for row in weight_rows:
        rid = _extract_int(row, "id")
        publish_ts = _extract_int(row, "publish_ts")
        if rid is None or publish_ts is None:
            continue
        pairs.append((rid, publish_ts))
    pairs.sort(key=lambda x: (-x[1], -x[0]))
    return [rid for rid, _ in pairs[:count]]


def _latest_campaign_ids_from_ids(ids: list[int], count: int) -> list[int]:
    if count <= 0:
        return []
    uniq = list(dict.fromkeys(ids))
    return sorted(uniq, reverse=True)[:count]


def _split_segment_circles(
    ids: list[int],
    weights: dict[int, float],
    whitelist: set[int],
    threshold: float,
    priority_size: int,
    stale_priority_ids: set[int] | None = None,
) -> tuple[list[int], list[int]]:
    # Compatibility helper for older callers. The ordinary scheduler no longer
    # uses this computed split; its persisted cycle uses source snapshots.
    uniq = list(dict.fromkeys(ids))
    stale_set = set(stale_priority_ids or set())
    priority_set: set[int] = set(whitelist)
    priority_set.update(stale_set)
    ranked = sorted(uniq, key=lambda x: (-weights.get(x, 0.0), x))
    for sid in ranked[: max(0, priority_size)]:
        priority_set.add(sid)
    for sid in uniq:
        if weights.get(sid, 0.0) >= threshold:
            priority_set.add(sid)

    def _prio_key(sid: int) -> tuple[int, int, float, int]:
        return (
            0 if sid in whitelist else 1,
            0 if sid in stale_set else 1,
            -weights.get(sid, 0.0),
            sid,
        )

    priority = sorted([x for x in uniq if x in priority_set], key=_prio_key)
    regular = sorted(
        [x for x in uniq if x not in priority_set],
        key=lambda x: (-weights.get(x, 0.0), x),
    )
    return priority, regular


def _stale_segment_priority_ids(
    ids: list[int],
    weight_rows: list[dict[str, object]],
    now_ts: int,
    stale_sec: int = _SEGMENT_STALE_PRIORITY_SEC,
) -> set[int]:
    uniq = list(dict.fromkeys(ids))
    by_id_built_ts: dict[int, int | None] = {}
    for row in weight_rows:
        rid = _extract_int(row, "id")
        if rid is None:
            continue
        by_id_built_ts[rid] = _extract_int(row, "built_ts")

    out: set[int] = set()
    limit_sec = max(60, int(stale_sec))
    for sid in uniq:
        built_ts = by_id_built_ts.get(sid)
        # Never built / unknown built date => treat as stale.
        if built_ts is None:
            out.add(sid)
            continue
        if now_ts - built_ts >= limit_sec:
            out.add(sid)
    return out


def _split_campaign_circles(
    ids: list[int],
    weights: dict[int, float],
    whitelist: set[int],
    priority_size: int,
    latest_priority_ids: list[int],
) -> tuple[list[int], list[int]]:
    uniq = list(dict.fromkeys(ids))
    latest_set = set(latest_priority_ids)
    # For equal weights, prefer newer campaign IDs first.
    wl_sorted = sorted([x for x in uniq if x in whitelist], key=lambda x: (-weights.get(x, 0.0), -x))
    latest_sorted = sorted([x for x in uniq if x in latest_set and x not in whitelist], key=lambda x: (-weights.get(x, 0.0), -x))
    non_wl = sorted([x for x in uniq if x not in whitelist], key=lambda x: (-weights.get(x, 0.0), -x))

    forced = wl_sorted + latest_sorted
    forced_set = set(forced)
    need = max(0, priority_size - len(forced))
    picked_non_wl = [x for x in non_wl if x not in forced_set][:need]
    priority_set = set(forced + picked_non_wl)

    priority = [x for x in (forced + picked_non_wl) if x in uniq]
    regular = [x for x in non_wl if x not in priority_set]
    return priority, regular


def _split_campaign_circles_with_super_priority(
    ids: list[int],
    weights: dict[int, float],
    whitelist: set[int],
    super_priority: set[int],
    priority_size: int,
    latest_priority_ids: list[int],
) -> tuple[list[int], list[int], list[int]]:
    """Partition campaign IDs into mutually exclusive super/priority/regular lanes."""

    ordered_ids = list(dict.fromkeys(int(value) for value in ids if int(value) > 0))
    super_ids = [value for value in ordered_ids if value in super_priority]
    ordinary_ids = [value for value in ordered_ids if value not in set(super_ids)]
    priority, regular = _split_campaign_circles(
        ordinary_ids,
        weights,
        whitelist - set(super_ids),
        priority_size,
        [value for value in latest_priority_ids if value not in set(super_ids)],
    )
    return super_ids, priority, regular


def _reconcile_campaign_rings(
    old_priority: deque[int] | None,
    old_regular: deque[int] | None,
    priority_ids: list[int],
    regular_ids: list[int],
) -> tuple[deque[int], deque[int]]:
    return (
        _reconcile_ring(old_priority, priority_ids, new_to_front=True),
        _reconcile_ring(old_regular, regular_ids),
    )


def _force_due_campaigns_to_priority(
    priority_ids: list[int],
    regular_ids: list[int],
    due_ids: list[int],
) -> tuple[list[int], list[int]]:
    planned = set(priority_ids) | set(regular_ids)
    due = [cid for cid in dict.fromkeys(due_ids) if cid in planned]
    if not due:
        return priority_ids, regular_ids
    due_set = set(due)
    return (
        due + [cid for cid in priority_ids if cid not in due_set],
        [cid for cid in regular_ids if cid not in due_set],
    )


def _merge_campaign_trigger_audit_ids(due_ids: list[int], audit_ids: list[int]) -> list[int]:
    """Keep audit-discovered published campaigns in the trigger plan.

    The narrow due SQL can miss campaigns that still need a regular trigger
    pass for newly-added contacts. The periodic all-published audit is the
    safety net for those campaigns, so its ids must survive more than one
    scheduler tick.
    """
    return list(dict.fromkeys(list(due_ids or []) + list(audit_ids or [])))


def _effective_task_retry_max(config: RetryConfig, task: RunningTask) -> int:
    """Return the effective maximum number of starts for one task.

    Segment retries are deliberately a separate host-profile policy.  Keep
    this calculation shared by the completion gate and the respawn path so a
    segment configured for retries is not filtered out by the generic
    ``task_retry_max`` setting before ``_respawn_task`` can apply its policy.
    """
    if task.task_type == "plugins_apply" and task.manual_request_id is not None:
        # The native transaction may already have changed files or the database.
        return 1
    retry_max = int(config.task_retry_max)
    if task.manual_request_id is None and task.task_type == "campaign_trigger" and retry_max == 1:
        retry_max = _CAMPAIGN_TRIGGER_AUTOMATIC_RETRY_CAP
    if task.manual_request_id is None and task.task_type == "segment" and task.entity_id is not None:
        # ``segment_retry_count`` is a historical key name, but its current
        # contract is an inclusive total-start cap. Do not add an implicit
        # initial attempt: a profile value of 3 means starts 1..3 exactly.
        segment_start_limit = max(1, int(getattr(config, "segment_retry_count", 2) or 0))
        retry_max = segment_start_limit
    return retry_max
