from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
import re

from mcd_agent import __version__
from mcd_agent.db import MauticDB


SCHEMA = "mcd-contact-field-metadata-v1"
CAPABILITY = SCHEMA
MAX_FIELDS = 5000


def _generated_at() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _optional_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def contact_field_metadata_error(message: str, *, code: str = "collection_failed") -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "schema_version": "1",
        "capability": CAPABILITY,
        "mcd_version": __version__,
        "status": "error",
        "generated_at": _generated_at(),
        "field_count": 0,
        "fields": [],
        "errors": [
            {
                "code": str(code or "collection_failed"),
                "message": str(message or "contact field metadata collection failed"),
                "retryable": True,
            }
        ],
    }


def collect_contact_field_metadata_report(db: MauticDB) -> dict[str, Any]:
    prefix = str(db.cfg.table_prefix or "")
    field_table = db._safe_table(f"{prefix}lead_fields")
    contact_table = db._safe_table(f"{prefix}leads")
    rows = db.fetch_rows(
        f"""
        SELECT
          lf.`alias` AS field_alias,
          lf.`label` AS field_label,
          CASE WHEN COALESCE(lf.`is_fixed`, 0) = 1 THEN 'native' ELSE 'custom' END AS field_classification,
          lf.`type` AS field_type,
          NULLIF(TRIM(COALESCE(lf.`field_group`, '')), '') AS field_group,
          NULLIF(TRIM(COALESCE(lf.`object`, '')), '') AS field_object,
          c.`DATA_TYPE` AS storage_type,
          COALESCE(NULLIF(lf.`char_length_limit`, 0), c.`CHARACTER_MAXIMUM_LENGTH`) AS max_length,
          c.`NUMERIC_PRECISION` AS numeric_precision,
          c.`NUMERIC_SCALE` AS numeric_scale
        FROM `{field_table}` lf
        LEFT JOIN `INFORMATION_SCHEMA`.`COLUMNS` c
          ON c.`TABLE_SCHEMA` = DATABASE()
         AND c.`TABLE_NAME` = '{contact_table}'
         AND c.`COLUMN_NAME` = lf.`alias`
        WHERE COALESCE(NULLIF(TRIM(lf.`object`), ''), 'lead') = 'lead'
        ORDER BY lf.`field_order`, lf.`id`
        LIMIT 5001
        """,
        limit=MAX_FIELDS + 1,
        statement_timeout_sec=5,
    )
    if len(rows) > MAX_FIELDS:
        raise ValueError("contact_field_metadata_limit_exceeded")
    fields: list[dict[str, Any]] = []
    for row in rows:
        alias = str(row.get("field_alias") or "").strip()
        if not alias or len(alias) > 64 or not re.fullmatch(r"[A-Za-z0-9_]+", alias):
            raise ValueError("contact_field_metadata_alias_invalid")
        classification = str(row.get("field_classification") or "custom").strip().lower()
        if classification not in {"native", "custom"}:
            classification = "custom"
        fields.append(
            {
                "alias": alias,
                "label": str(row.get("field_label") or "")[:255],
                "type": str(row.get("field_type") or "")[:64],
                "custom": classification == "custom",
                "classification": classification,
                "field_type": str(row.get("field_type") or "")[:64],
                "group": str(row.get("field_group"))[:64] if row.get("field_group") is not None else None,
                "object": str(row.get("field_object"))[:64] if row.get("field_object") is not None else None,
                "storage_type": str(row.get("storage_type"))[:64] if row.get("storage_type") is not None else None,
                "max_length": _optional_int(row.get("max_length")),
                "numeric_precision": _optional_int(row.get("numeric_precision")),
                "numeric_scale": _optional_int(row.get("numeric_scale")),
            }
        )
    return {
        "schema": SCHEMA,
        "schema_version": "1",
        "capability": CAPABILITY,
        "mcd_version": __version__,
        "status": "ok",
        "generated_at": _generated_at(),
        "field_count": len(fields),
        "fields": fields,
        "errors": [],
    }


def observe(install: Any, store: Any, *, now_ts: float, interval_sec: int) -> dict[str, Any]:
    """Refresh on the ordinary push cadence; persist metadata in runtime_sync.

    This is observation only. A failed refresh never becomes an authoritative
    empty list and never exposes database exception/credential details.
    """
    uid = str(getattr(install, "instance_uid", "") or "")
    root = str(getattr(install, "root", "") or "")
    db = getattr(install, "db", None)
    binding = [root, str(getattr(db, "host", "")), str(getattr(db, "port", "")),
               str(getattr(db, "name", "")), str(getattr(db, "table_prefix", ""))]
    key = "contact_field_metadata:" + uid
    previous = store.get_runtime_sync(key) if store is not None else None
    if not isinstance(previous, dict) or previous.get("binding") != binding:
        previous = {}
    prior = previous.get("observation")
    if not isinstance(prior, dict) or prior.get("schema") != SCHEMA or not isinstance(prior.get("fields"), list) or len(prior["fields"]) > MAX_FIELDS:
        prior = None
    try:
        age = float(now_ts) - float(previous.get("checked_at", -1))
    except (TypeError, ValueError):
        age = -1
    if prior is not None and 0 <= age < max(1, int(interval_sec)):
        return prior
    try:
        if db is None:
            raise ValueError("database_context_unavailable")
        current = collect_contact_field_metadata_report(MauticDB(db))
        current.update(complete=True, last_known=False, last_known_generated_at=None)
    except Exception:
        current = contact_field_metadata_error("Contact field metadata unavailable; retry on ordinary poll")
        known = prior is not None and (prior.get("complete") is True or prior.get("last_known") is True)
        current.update(complete=False, last_known=known, last_known_generated_at=None)
        if known:
            current["fields"] = prior["fields"]
            current["field_count"] = len(prior["fields"])
            current["last_known_generated_at"] = prior.get("last_known_generated_at") or prior.get("generated_at")
    if store is not None:
        store.put_runtime_sync(key, {"binding": binding, "checked_at": float(now_ts), "observation": current})
    return current
