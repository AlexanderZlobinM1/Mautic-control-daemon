"""Mautic campaign due-work and progress queries."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


class RowReader(Protocol):
    def fetch_rows(self, query_template: str, *, limit: int, context: dict[str, str]) -> list[dict[str, object]]: ...


class CampaignReader(RowReader, Protocol):
    def fetch_count(self, query_template: str, *, context: dict[str, str]) -> int: ...


@dataclass(frozen=True)
class CampaignTriggerProgressSnapshot:
    due_event_logs: int
    due_root_actions: int
    due_no_action_branches: int
    pending_event_logs: int
    triggered_event_logs: int
    max_triggered_at: str
    next_scheduled_at: str = ""
    sent_email_stats: int = 0
    max_email_sent_at: str = ""

    @property
    def due_total(self) -> int:
        return (
            max(0, int(self.due_event_logs or 0))
            + max(0, int(self.due_root_actions or 0))
            + max(0, int(self.due_no_action_branches or 0))
        )

    def progress_key(self) -> tuple[int, int, int, int, int, str, str, int, str]:
        return (
            self.due_total,
            max(0, int(self.due_event_logs or 0)),
            max(0, int(self.due_no_action_branches or 0)),
            max(0, int(self.pending_event_logs or 0)),
            max(0, int(self.triggered_event_logs or 0)),
            str(self.max_triggered_at or ""),
            str(self.next_scheduled_at or ""),
            max(0, int(self.sent_email_stats or 0)),
            str(self.max_email_sent_at or ""),
        )


def _campaign_trigger_event_log_due_exists_sql(campaign_id: int) -> str:
    cid = int(campaign_id)
    return (
        "SELECT COUNT(*) AS cnt FROM ("
        "SELECT 1 "
        "FROM {prefix}campaigns c "
        f"WHERE c.id = {cid} "
        "  AND c.is_published = 1 "
        "  AND (c.publish_up IS NULL OR c.publish_up <= '{now_utc}') "
        "  AND (c.publish_down IS NULL OR c.publish_down >= '{now_utc}') "
        "  AND EXISTS ("
        "    SELECT 1 "
        "    FROM {prefix}campaign_lead_event_log el "
        "    WHERE el.campaign_id = c.id "
        "      AND el.is_scheduled = 1 "
        "      AND ("
        "        (el.trigger_date IS NOT NULL AND el.trigger_date <= '{now_event_log}') "
        "        OR el.trigger_date IS NULL"
        "      ) "
        "    LIMIT 1"
        "  ) "
        "LIMIT 1"
        ") q"
    )


def _campaign_trigger_root_action_due_exists_sql(campaign_id: int) -> str:
    cid = int(campaign_id)
    return (
        "SELECT COUNT(*) AS cnt FROM ("
        "SELECT 1 "
        "FROM {prefix}campaigns c "
        f"WHERE c.id = {cid} "
        "  AND c.is_published = 1 "
        "  AND (c.publish_up IS NULL OR c.publish_up <= '{now_utc}') "
        "  AND (c.publish_down IS NULL OR c.publish_down >= '{now_utc}') "
        "  AND EXISTS ("
        "    SELECT 1 "
        "    FROM {prefix}campaign_events ce "
        "    INNER JOIN {prefix}campaign_leads cld "
        "      ON cld.campaign_id = c.id "
        "     AND cld.manually_removed = 0 "
        "     AND cld.date_last_exited IS NULL "
        "    WHERE ce.campaign_id = c.id "
        "      AND ce.event_type IN ('action', 'condition') "
        "      AND ce.parent_id IS NULL "
        "      AND ("
        "        ce.trigger_mode IN ('immediate', 'interval') "
        "        OR ce.trigger_mode IS NULL "
        "        OR ("
        "          ce.trigger_mode = 'date' "
        "          AND (ce.trigger_date IS NULL OR ce.trigger_date <= '{now_utc}')"
        "        )"
        "      ) "
        "      AND NOT EXISTS ("
        "        SELECT 1 "
        "        FROM {prefix}campaign_lead_event_log el0 "
        "        WHERE el0.campaign_id = cld.campaign_id "
        "          AND el0.lead_id = cld.lead_id "
        "          AND el0.rotation <=> cld.rotation "
        "        LIMIT 1"
        "      ) "
        "    LIMIT 1"
        "  ) "
        "LIMIT 1"
        ") q"
    )


def _campaign_trigger_no_action_due_exists_sql(campaign_id: int) -> str:
    cid = int(campaign_id)
    interval_due_expr = (
        "CASE LOWER(COALESCE(ce.trigger_interval_unit, 'd')) "
        "WHEN 'i' THEN DATE_ADD(parent_log.date_triggered, INTERVAL COALESCE(ce.trigger_interval, 0) MINUTE) "
        "WHEN 'h' THEN DATE_ADD(parent_log.date_triggered, INTERVAL COALESCE(ce.trigger_interval, 0) HOUR) "
        "WHEN 'd' THEN DATE_ADD(parent_log.date_triggered, INTERVAL COALESCE(ce.trigger_interval, 0) DAY) "
        "WHEN 'm' THEN DATE_ADD(parent_log.date_triggered, INTERVAL COALESCE(ce.trigger_interval, 0) MONTH) "
        "WHEN 'y' THEN DATE_ADD(parent_log.date_triggered, INTERVAL COALESCE(ce.trigger_interval, 0) YEAR) "
        "ELSE DATE_ADD(parent_log.date_triggered, INTERVAL COALESCE(ce.trigger_interval, 0) DAY) "
        "END"
    )
    return (
        "SELECT COUNT(*) AS cnt FROM ("
        "SELECT 1 "
        "FROM {prefix}campaigns c "
        f"WHERE c.id = {cid} "
        "  AND c.is_published = 1 "
        "  AND (c.publish_up IS NULL OR c.publish_up <= '{now_utc}') "
        "  AND (c.publish_down IS NULL OR c.publish_down >= '{now_utc}') "
        "  AND EXISTS ("
        "    SELECT 1 "
        "    FROM {prefix}campaign_events d "
        "    INNER JOIN {prefix}campaign_events ce "
        "      ON ce.parent_id = d.id "
        "     AND ce.decision_path = 'no' "
        "     AND ce.event_type IN ('action', 'condition') "
        "    INNER JOIN {prefix}campaign_lead_event_log parent_log "
        "      ON parent_log.campaign_id = c.id "
        "     AND parent_log.event_id = d.parent_id "
        "     AND parent_log.date_triggered IS NOT NULL "
        "    INNER JOIN {prefix}campaign_leads cld "
        "      ON cld.campaign_id = parent_log.campaign_id "
        "     AND cld.lead_id = parent_log.lead_id "
        "     AND cld.rotation <=> parent_log.rotation "
        "     AND cld.manually_removed = 0 "
        "     AND cld.date_last_exited IS NULL "
        "    WHERE d.campaign_id = c.id "
        "      AND d.event_type = 'decision' "
        "      AND d.parent_id IS NOT NULL "
        "      AND ("
        "        ce.trigger_mode = 'immediate' "
        "        OR ce.trigger_mode IS NULL "
        "        OR ("
        "          ce.trigger_mode = 'date' "
        "          AND (ce.trigger_date IS NULL OR ce.trigger_date <= '{now_utc}')"
        "        ) "
        "        OR ("
        "          ce.trigger_mode = 'interval' "
        "          AND parent_log.date_triggered IS NOT NULL "
        f"          AND ({interval_due_expr}) <= '{{now_utc}}'"
        "        )"
        "      ) "
        "      AND NOT EXISTS ("
        "        SELECT 1 "
        "        FROM {prefix}campaign_lead_event_log dlog "
        "        WHERE dlog.campaign_id = parent_log.campaign_id "
        "          AND dlog.event_id = d.id "
        "          AND dlog.lead_id = parent_log.lead_id "
        "          AND dlog.rotation <=> parent_log.rotation "
        "        LIMIT 1"
        "      ) "
        "    LIMIT 1"
        "  ) "
        "LIMIT 1"
        ") q"
    )


def _campaign_trigger_event_log_progress_sql(campaign_id: int) -> str:
    cid = int(campaign_id)
    return (
        "SELECT "
        "  SUM(CASE WHEN el.is_scheduled = 1 THEN 1 ELSE 0 END) AS pending_event_logs, "
        "  SUM(CASE WHEN el.date_triggered IS NOT NULL THEN 1 ELSE 0 END) AS triggered_event_logs, "
        "  COALESCE(DATE_FORMAT(MAX(el.date_triggered), '%Y-%m-%d %H:%i:%s'), '') AS max_triggered_at, "
        "  COALESCE(DATE_FORMAT(MIN(CASE "
        "    WHEN el.is_scheduled = 1 THEN el.trigger_date ELSE NULL "
        "  END), '%Y-%m-%d %H:%i:%s'), '') AS next_scheduled_at "
        "FROM {prefix}campaign_lead_event_log el "
        f"WHERE el.campaign_id = {cid}"
    )


def _campaign_trigger_email_progress_sql(campaign_id: int) -> str:
    cid = int(campaign_id)
    return (
        "SELECT "
        "  COUNT(es.id) AS sent_email_stats, "
        "  COALESCE(DATE_FORMAT(MAX(es.date_sent), '%Y-%m-%d %H:%i:%s'), '') AS max_email_sent_at "
        "FROM {prefix}email_stats es "
        "INNER JOIN {prefix}campaign_events ce ON ce.id = es.source_id "
        "WHERE es.source = 'campaign.event' "
        f"  AND ce.campaign_id = {cid}"
    )


def _campaign_trigger_latest_failed_reason_sql(campaign_id: int) -> str:
    cid = int(campaign_id)
    return (
        "SELECT "
        "  COALESCE(DATE_FORMAT(fl.date_added, '%Y-%m-%d %H:%i:%s'), '') AS date_added, "
        "  COALESCE(LEFT(fl.reason, 240), '') AS reason "
        "FROM {prefix}campaign_lead_event_failed_log fl "
        "INNER JOIN {prefix}campaign_lead_event_log el ON el.id = fl.log_id "
        f"WHERE el.campaign_id = {cid} "
        "ORDER BY fl.date_added DESC "
        "LIMIT 1"
    )


def _campaign_trigger_latest_failed_reason(db: RowReader, campaign_id: int, sql_ctx: dict[str, str]) -> str:
    try:
        rows = db.fetch_rows(_campaign_trigger_latest_failed_reason_sql(int(campaign_id)), limit=1, context=sql_ctx)
    except Exception:
        return ""
    if not rows:
        return ""
    row = rows[0]
    reason = str(row.get("reason") or "").strip()
    date_added = str(row.get("date_added") or "").strip()
    if not reason:
        return ""
    return f"{date_added} {reason}".strip()


def _row_int(row: dict[str, object], key: str) -> int:
    try:
        return int(row.get(key) or 0)
    except Exception:
        return 0


def _campaign_trigger_progress_snapshot(
    db: CampaignReader,
    campaign_id: int,
    sql_ctx: dict[str, str],
) -> CampaignTriggerProgressSnapshot:
    cid = int(campaign_id)
    due_event_logs = db.fetch_count(_campaign_trigger_event_log_due_exists_sql(cid), context=sql_ctx)
    due_root_actions = db.fetch_count(_campaign_trigger_root_action_due_exists_sql(cid), context=sql_ctx)
    due_no_action_branches = db.fetch_count(_campaign_trigger_no_action_due_exists_sql(cid), context=sql_ctx)
    rows = db.fetch_rows(_campaign_trigger_event_log_progress_sql(cid), limit=1, context=sql_ctx)
    row = rows[0] if rows else {}
    email_rows = db.fetch_rows(_campaign_trigger_email_progress_sql(cid), limit=1, context=sql_ctx)
    email_row = email_rows[0] if email_rows else {}
    return CampaignTriggerProgressSnapshot(
        due_event_logs=max(0, int(due_event_logs or 0)),
        due_root_actions=max(0, int(due_root_actions or 0)),
        due_no_action_branches=max(0, int(due_no_action_branches or 0)),
        pending_event_logs=_row_int(row, "pending_event_logs"),
        triggered_event_logs=_row_int(row, "triggered_event_logs"),
        max_triggered_at=str(row.get("max_triggered_at") or ""),
        next_scheduled_at=str(row.get("next_scheduled_at") or ""),
        sent_email_stats=_row_int(email_row, "sent_email_stats"),
        max_email_sent_at=str(email_row.get("max_email_sent_at") or ""),
    )
