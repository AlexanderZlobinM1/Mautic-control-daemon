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
