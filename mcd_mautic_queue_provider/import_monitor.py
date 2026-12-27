"""Mautic batch import ownership and monitor projection."""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping
import json
import logging

from mcd_mautic_queue_provider.campaign_progress import RowReader
from mcd_scheduler_core.rings import unique_positive_ids as _unique_positive_ids


_SQL_IMPORT_MONITOR_ROWS = (
    "SELECT id, status, date_added, date_started, date_ended, line_count, properties "
    "FROM {prefix}imports "
    "WHERE is_published = 1 "
    "AND (status IN (1,2,3,4,5,6,7) "
    "OR LOWER(CAST(status AS CHAR)) IN ("
    "'queued','pending','in_progress','processing','running','delayed',"
    "'imported','completed','complete','done','success','failed','error','stopped','cancelled','canceled'"
    ") "
    "OR date_ended >= DATE_SUB('{now_utc}', INTERVAL 10 MINUTE)) "
    "ORDER BY "
    "CASE "
    "WHEN status IN (2) OR LOWER(CAST(status AS CHAR)) IN ('in_progress','processing','running') THEN 0 "
    "WHEN status IN (7) OR LOWER(CAST(status AS CHAR)) = 'delayed' THEN 1 "
    "WHEN status IN (1) OR LOWER(CAST(status AS CHAR)) IN ('queued','pending') THEN 2 "
    "ELSE 3 END, "
    "COALESCE(date_started, date_added, date_ended) DESC, id DESC "
    "LIMIT 80"
)


def _has_import_date_value(raw: object) -> bool:
    text = str(raw or "").strip()
    if not text:
        return False
    return not text.startswith("0000-00-00")


def _import_position_unfinished(row: Mapping[str, object]) -> bool:
    """Return whether a row proves that a Mautic batch stopped before its end."""
    try:
        line_count = int(row.get("line_count", 0) or 0)
    except (TypeError, ValueError):
        return False
    if line_count <= 0:
        return False
    payload = row.get("properties")
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (TypeError, ValueError):
            return False
    if not isinstance(payload, Mapping):
        return False
    if "line" not in payload:
        return False
    try:
        line = int(payload.get("line") or 0)
    except (TypeError, ValueError):
        return False
    return line < line_count


def _import_row_is_historical_partial(row: Mapping[str, object], cutoff_utc: str) -> bool:
    """Return whether a partial row ended before the durable admission baseline."""
    cutoff = str(cutoff_utc or "").strip()
    date_ended = str(row.get("date_ended") or "").strip()
    return bool(
        cutoff
        and _import_position_unfinished(row)
        and _has_import_date_value(date_ended)
        and date_ended < cutoff
    )


def _classify_import_monitor_row(row: dict[str, object]) -> tuple[str, str, str]:
    status_raw = str(row.get("status", "") or "").strip().lower()
    status_raw = status_raw.replace(" ", "_").replace("-", "_")
    unfinished = _import_position_unfinished(row)
    # Mautic can set date_ended after a partial batch while leaving a queued or
    # delayed status and an unfinished line position. Preserve that live
    # ownership; otherwise the monitor would emit a false success and enqueue
    # completed-segment follow-up/full-scan work too early.
    if unfinished and status_raw in {"2", "6", "in_progress", "processing", "running", "manual"}:
        return "running", "", "processing"
    if unfinished and status_raw in {"1", "7", "queued", "pending", "delayed"}:
        variant = "delayed" if status_raw in {"7", "delayed"} else ""
        return "queued", variant, "delayed" if variant else "queued"
    # Once the position is complete, or when no unfinished position is
    # available, date_ended remains terminal evidence across Mautic 4-7 and
    # wins over stale queued/running status values.
    if _has_import_date_value(row.get("date_ended")):
        if status_raw in {"4", "failed", "error"}:
            return "done", "", "error"
        if status_raw in {"5", "stopped", "cancelled", "canceled", "paused"}:
            return "done", "stopped", "stopped"
        return "done", "", "success"
    if status_raw in {"2", "6", "in_progress", "processing", "running", "manual"}:
        return "running", "", "processing"
    if status_raw in {"7", "delayed"}:
        return "queued", "delayed", "delayed"
    if status_raw in {"1", "queued", "pending"}:
        return "queued", "", "queued"
    if status_raw in {"4", "failed", "error"}:
        return "done", "", "error"
    if status_raw in {"5", "stopped", "cancelled", "canceled"}:
        return "queued", "stopped", "stopped"
    if status_raw in {"3", "imported", "completed", "complete", "done", "success"}:
        return "done", "", "success"
    return "queued", "", "queued"


def _import_target_segment_ids(properties: object) -> list[int]:
    """Read only the explicit Mautic import target-list setting.

    Imports can add contacts directly to a segment through ``defaults.list``.
    That write races a concurrent native segment update for the same segment.
    The payload is JSON on supported Mautic versions; invalid or unfamiliar
    payloads are deliberately ignored instead of being deserialized.
    """
    payload = properties
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (TypeError, ValueError):
            return []
    if not isinstance(payload, dict):
        return []
    defaults = payload.get("defaults")
    if not isinstance(defaults, dict):
        return []
    raw_lists = defaults.get("list")
    values = list(raw_lists) if isinstance(raw_lists, (list, tuple, set)) else [raw_lists]
    return _unique_positive_ids(values)


def _import_monitor_target_segment_ids(
    import_monitor: dict[str, object] | None,
    *,
    lanes: set[str] | None = None,
    successful_only: bool = False,
) -> dict[int, list[int]]:
    """Return explicit import target segments keyed by import id."""
    if not isinstance(import_monitor, dict):
        return {}
    wanted_lanes = lanes or {"queued", "running", "done"}
    statuses = import_monitor.get("item_statuses")
    statuses = statuses if isinstance(statuses, dict) else {}
    raw_targets = import_monitor.get("target_segments_by_import")
    raw_targets = raw_targets if isinstance(raw_targets, dict) else {}
    out: dict[int, list[int]] = {}
    for lane in wanted_lanes:
        raw_ids = import_monitor.get(lane)
        if not isinstance(raw_ids, (list, tuple, set, deque)):
            continue
        for import_id in _unique_positive_ids(list(raw_ids)):
            if successful_only and str(statuses.get(str(import_id), "")).lower() != "success":
                continue
            targets = _unique_positive_ids(list(raw_targets.get(str(import_id), []) or []))
            if targets:
                out[import_id] = targets
    return out


def _fetch_import_monitor_snapshot(
    db: RowReader,
    root: str,
    sql_ctx: dict[str, str],
) -> dict[str, object]:
    cutoff_utc = str(sql_ctx.get("import_pending_cutoff_utc") or "").strip()
    if not cutoff_utc:
        logging.warning("[%s] import monitor baseline is not durable; ownership stays closed", root)
        return {
            "queued": [],
            "running": [],
            "done": [],
            "item_variants": {},
            "item_statuses": {},
            "target_segments_by_import": {},
        }
    rows = db.fetch_rows(_SQL_IMPORT_MONITOR_ROWS, limit=80, context=sql_ctx)
    queued: list[int] = []
    running: list[int] = []
    done: list[int] = []
    variants: dict[str, list[int]] = {}
    statuses: dict[str, str] = {}
    targets_by_import: dict[str, list[int]] = {}
    for row in rows:
        try:
            import_id = int(row.get("id", 0) or 0)
        except Exception:
            continue
        if import_id <= 0:
            continue
        if _import_row_is_historical_partial(row, cutoff_utc):
            continue
        lane, variant, status = _classify_import_monitor_row(row)
        if lane == "running":
            running.append(import_id)
        elif lane == "done":
            done.append(import_id)
        else:
            queued.append(import_id)
        if variant:
            variants.setdefault(variant, []).append(import_id)
        if status:
            statuses[str(import_id)] = status
        targets = _import_target_segment_ids(row.get("properties"))
        if targets:
            targets_by_import[str(import_id)] = targets
    return {
        "queued": _unique_positive_ids(queued),
        "running": _unique_positive_ids(running),
        "done": _unique_positive_ids(done),
        "item_variants": {k: _unique_positive_ids(v) for k, v in variants.items()},
        "item_statuses": statuses,
        "target_segments_by_import": targets_by_import,
    }


def _import_monitor_cycle_snapshot(import_monitor: dict[str, object] | None) -> dict[str, object] | None:
    if not isinstance(import_monitor, dict):
        return None
    queued = _unique_positive_ids(list(import_monitor.get("queued") or []))
    running = _unique_positive_ids(list(import_monitor.get("running") or []))
    done = _unique_positive_ids(list(import_monitor.get("done") or []))
    planned = _unique_positive_ids(queued + running + done)
    payload: dict[str, object] = {
        "task_type": "import",
        "queued": queued[:200],
        "done": done[:200],
        "running": running[:200],
        "total": len(planned),
    }
    raw_variants = import_monitor.get("item_variants") if isinstance(import_monitor.get("item_variants"), dict) else {}
    variants: dict[str, list[int]] = {}
    planned_set = set(planned)
    for variant, ids in raw_variants.items():
        key = str(variant or "").strip().lower()
        if not key:
            continue
        values = [eid for eid in _unique_positive_ids(list(ids or [])) if eid in planned_set]
        if values:
            variants[key] = values[:200]
    if variants:
        payload["item_variants"] = variants
    raw_statuses = import_monitor.get("item_statuses") if isinstance(import_monitor.get("item_statuses"), dict) else {}
    statuses: dict[str, str] = {}
    for raw_id, raw_status in raw_statuses.items():
        try:
            eid = int(raw_id)
        except Exception:
            continue
        status = str(raw_status or "").strip().lower()
        if eid > 0 and eid in planned_set and status:
            statuses[str(eid)] = status
    if statuses:
        payload["item_statuses"] = statuses
    return payload


def _valid_import_monitor_snapshot(value: object) -> bool:
    return isinstance(value, Mapping) and {"queued", "running", "done"}.issubset(value.keys())
