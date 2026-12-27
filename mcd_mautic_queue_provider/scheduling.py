"""Mautic task cadence and capacity from the configured workload profile."""

from __future__ import annotations

from typing import Protocol


class SegmentSlots(Protocol):
    segment_mode: str
    segment_throttle_whitelist_only: bool
    segment_throttle_whitelist_parallel: int
    segment_priority_parallel_throttled: int
    segment_regular_parallel_throttled: int
    segment_priority_parallel_idle: int
    segment_regular_parallel_idle: int


def campaign_priority_capacity(config: object) -> int | None:
    """Return the shared per-instance cap for priority campaign work.

    The ordinary ring scheduler already applies ``campaign_total_parallel``.
    Priority/liveness work is admitted by a separate executor, so it must
    derive the same cap locally or trigger and rebuild lanes can bypass it.
    ``None`` preserves compatibility for configurations that predate the
    campaign lane settings.
    """
    explicit = max(0, int(getattr(config, "campaign_total_parallel", 0) or 0))
    if explicit > 0:
        return explicit
    configured = max(
        max(0, int(getattr(config, "campaign_priority_parallel", 0) or 0))
        + max(0, int(getattr(config, "campaign_regular_parallel", 0) or 0)),
        max(0, int(getattr(config, "campaign_trigger_priority_parallel", 0) or 0))
        + max(0, int(getattr(config, "campaign_trigger_regular_parallel", 0) or 0)),
        max(0, int(getattr(config, "campaign_rebuild_priority_parallel", 0) or 0))
        + max(0, int(getattr(config, "campaign_rebuild_regular_parallel", 0) or 0)),
        max(0, int(getattr(config, "campaign_update_priority_parallel", 0) or 0))
        + max(0, int(getattr(config, "campaign_update_regular_parallel", 0) or 0)),
    )
    return configured or None


def effective_segment_regular_slot_limit(
    config: SegmentSlots,
    throttled_active: bool,
) -> int:
    """Return the ordinary worker budget without static priority capacity."""
    if config.segment_mode == "classic_loop":
        return 1
    if throttled_active:
        if config.segment_throttle_whitelist_only:
            return 0
        return max(0, int(config.segment_regular_parallel_throttled or 0))
    return max(0, int(config.segment_regular_parallel_idle or 0))


def effective_segment_slot_limit(
    config: SegmentSlots,
    throttled_active: bool,
) -> int:
    if config.segment_mode == "classic_loop":
        return 1
    if throttled_active:
        if config.segment_throttle_whitelist_only:
            return max(0, int(config.segment_throttle_whitelist_parallel or 0))
        return max(0, int(config.segment_priority_parallel_throttled or 0)) + max(
            0,
            int(config.segment_regular_parallel_throttled or 0),
        )
    return max(0, int(config.segment_priority_parallel_idle or 0)) + max(
        0,
        int(config.segment_regular_parallel_idle or 0),
    )


def task_repeat_interval_sec(config: object, task_type: str) -> int:
    if task_type == "segment":
        return max(0, int(getattr(config, "segment_full_scan_interval_sec", 0) or 0))
    if task_type == "segment_sql":
        return max(0, int(getattr(config, "segment_sql_min_repeat_sec", 0)))
    if task_type == "import":
        return max(0, int(getattr(config, "import_poll_interval_sec", 0) or 0))
    if task_type == "campaign_trigger":
        min_repeat = max(0, int(getattr(config, "campaign_trigger_min_repeat_sec", 0)))
        audit_interval = max(0, int(getattr(config, "campaign_trigger_audit_interval_sec", 0) or 0))
        # One per-campaign trigger pass processes all currently available
        # batches. If SQL still sees the campaign as due immediately after
        # that pass, relaunching the same ID every daemon tick creates a
        # no-op storm. Keep retries aligned with the audit/planner cadence.
        return max(min_repeat, audit_interval)
    if task_type in {"campaign_super_priority", "segment_super_priority"}:
        return 60
    if task_type in {"campaign_rebuild", "campaign_update"}:
        return max(0, int(getattr(config, "campaign_rebuild_min_repeat_sec", 0)))
    return 0


_CAMPAIGN_EXACT_TASK_TYPES = frozenset(
    {"campaign_update", "campaign_rebuild", "campaign_trigger", "campaign_super_priority"}
)
_STATIC_SEGMENT_TASK_TYPES = frozenset({"segment_priority", "segment_super_priority"})
_SEGMENT_RUNTIME_TASK_TYPES = frozenset({"segment", "segment_sql", "import", *_STATIC_SEGMENT_TASK_TYPES})
_SCHEDULER_SEGMENT_TASK_TYPES = _SEGMENT_RUNTIME_TASK_TYPES
_SCHEDULER_CAMPAIGN_TASK_TYPES = _CAMPAIGN_EXACT_TASK_TYPES
_SCHEDULER_SUPER_PRIORITY_TASK_TYPES = frozenset({"segment_super_priority", "campaign_super_priority"})
_SCHEDULER_PRIORITY_SEGMENT_TASK_TYPES = frozenset(
    {"segment", "segment_priority", "segment_super_priority", "segment_recurring_priority"}
)
_SCHEDULER_PRIORITY_CAMPAIGN_TASK_TYPES = frozenset(
    {"campaign_update", "campaign_rebuild", "campaign_trigger", "campaign_super_priority", "campaign_native_fallback"}
)
_SCHEDULER_PRIORITY_WORK_TASK_TYPES = (
    _SCHEDULER_PRIORITY_SEGMENT_TASK_TYPES | _SCHEDULER_PRIORITY_CAMPAIGN_TASK_TYPES
)
_SCHEDULER_WORK_TASK_TYPES = _SCHEDULER_SEGMENT_TASK_TYPES | _SCHEDULER_CAMPAIGN_TASK_TYPES
_SCHEDULER_SHARED_WORK_TASK_TYPES = frozenset(
    (_SCHEDULER_WORK_TASK_TYPES | _SCHEDULER_PRIORITY_WORK_TASK_TYPES)
    - _SCHEDULER_SUPER_PRIORITY_TASK_TYPES
)
_SCHEDULER_BASELINE_SEGMENT_TASK_TYPES = frozenset(
    _SCHEDULER_SEGMENT_TASK_TYPES - _SCHEDULER_SUPER_PRIORITY_TASK_TYPES
)
_SCHEDULER_BASELINE_CAMPAIGN_TASK_TYPES = _SCHEDULER_CAMPAIGN_TASK_TYPES - _SCHEDULER_SUPER_PRIORITY_TASK_TYPES
_SCHEDULER_BACKGROUND_TASK_TYPES = frozenset({"segment", "segment_sql"})


def scheduler_task_lane(task_type: str | None) -> str | None:
    normalized = str(task_type or "").strip().lower()
    if normalized in _SCHEDULER_SEGMENT_TASK_TYPES or normalized in _SCHEDULER_PRIORITY_SEGMENT_TASK_TYPES:
        return "segment"
    if normalized in _SCHEDULER_CAMPAIGN_TASK_TYPES or normalized in _SCHEDULER_PRIORITY_CAMPAIGN_TASK_TYPES:
        return "campaign"
    return None


def scheduler_baseline_lane(task_type: str | None) -> str | None:
    normalized = str(task_type or "").strip().lower()
    if normalized in _SCHEDULER_BASELINE_SEGMENT_TASK_TYPES:
        return "segment"
    if normalized in _SCHEDULER_BASELINE_CAMPAIGN_TASK_TYPES:
        return "campaign"
    return None


def scheduler_host_lane_limit(config: object, task_type: str | None) -> int:
    host_limit = max(0, int(getattr(config, "scheduler_host_max_parallel", 0) or 0))
    lane = scheduler_task_lane(task_type)
    if host_limit <= 0 or lane is None:
        return host_limit
    if lane == "segment":
        if str(getattr(config, "segment_mode", "")).strip().lower() == "classic_loop":
            configured = 1
        else:
            configured = max(0, int(getattr(config, "segment_priority_parallel_idle", 0) or 0)) + max(
                0,
                int(getattr(config, "segment_regular_parallel_idle", 0) or 0),
            )
    else:
        configured = max(0, int(getattr(config, "campaign_total_parallel", 0) or 0))
        if configured <= 0:
            configured = max(
                max(0, int(getattr(config, "campaign_priority_parallel", 0) or 0))
                + max(0, int(getattr(config, "campaign_regular_parallel", 0) or 0)),
                max(0, int(getattr(config, "campaign_trigger_priority_parallel", 0) or 0))
                + max(0, int(getattr(config, "campaign_trigger_regular_parallel", 0) or 0)),
                max(0, int(getattr(config, "campaign_rebuild_priority_parallel", 0) or 0))
                + max(0, int(getattr(config, "campaign_rebuild_regular_parallel", 0) or 0)),
            )
    return min(host_limit, configured if configured > 0 else host_limit)


def scheduler_capacity_key(root: str, task_type: str, entity_id: object) -> str:
    """Return one logical worker identity for host/instance accounting.

    Static wrappers, ordinary/adopted rows and native campaign variants can
    describe the same underlying Mautic work with different task type labels.
    Capacity must count that logical worker once, while keeping imports and
    full-segment workers distinct.
    """

    normalized = str(task_type or "").strip().lower()
    if normalized in {
        "segment",
        "segment_sql",
        "segment_priority",
        "segment_super_priority",
        "segment_recurring_priority",
    }:
        kind = "segment"
    elif normalized in {"campaign_update", "campaign_rebuild", "campaign_trigger", "campaign_super_priority"}:
        kind = "campaign"
    elif normalized == "campaign_native_fallback":
        kind = "campaign_native_fallback"
    elif normalized == "import":
        kind = "import"
    else:
        kind = normalized
    entity = "-" if entity_id is None else str(entity_id)
    return f"{root}|{kind}|{entity}"
