"""Typed, cached patch inventory derived from MCC package signatures.

The catalog is delivered by the existing desired-state runtime lane.  This
module never fetches a catalog, accepts SQL text, or creates a separate job.
It evaluates a bounded allowlist of file and database predicates and keeps the
last successful observation durable for ordinary state-push publication.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
from typing import Any, Mapping, Sequence

from mcd_agent.db import MauticDB
from mcd_agent.mautic_patch_stage import application_root


PATCH_INVENTORY_CATALOG_SCHEMA = "mcd-patch-inventory-catalog-v1"
PATCH_INVENTORY_SCHEMA = "mcd-patch-inventory-observation-v1"
PATCH_INVENTORY_RUNTIME_PREFIX = "patch_inventory:"
PATCH_INVENTORY_REFRESH_KEY = "patch_inventory_refresh_pending"
PATCH_INVENTORY_DAILY_KEY = "patch_inventory_daily_refresh"

_SHA256_RE = re.compile(r"(?:sha256:)?[0-9a-f]{64}")
_IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_TABLE_RE = re.compile(r"(?:\{prefix\})?[A-Za-z_][A-Za-z0-9_]{0,63}")
_VERSION_RE = re.compile(r"[0-9]+(?:\.[0-9]+){1,3}(?:[-+][A-Za-z0-9._-]+)?")
_MAX_PATCHES = 512
_MAX_PREDICATES = 256
_MAX_FILTERS = 8
_MAX_COUNT_ROWS = 10_000
_MAX_FILE_BYTES = 64 * 1024 * 1024


class PatchInventoryError(RuntimeError):
    pass


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_text(value: object) -> str:
    encoded = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _normalized_sha256(value: object, *, field: str) -> str:
    text = str(value or "").strip().lower()
    if _SHA256_RE.fullmatch(text) is None:
        raise PatchInventoryError(f"{field}_invalid")
    return text if text.startswith("sha256:") else "sha256:" + text


def runtime_key(instance_uid: str) -> str:
    return PATCH_INVENTORY_RUNTIME_PREFIX + str(instance_uid or "").strip()


def _normalize_file_predicate(raw: Mapping[str, Any]) -> dict[str, Any]:
    path = str(raw.get("path") or "").strip()
    pure = PurePosixPath(path)
    if not path or pure.is_absolute() or ".." in pure.parts or path != pure.as_posix():
        raise PatchInventoryError("patch_inventory_file_path_invalid")
    kind = str(raw.get("kind") or "").strip().lower()
    if kind == "path_state":
        state = str(raw.get("expected_state") or "").strip().lower()
        if state not in {"present", "absent"}:
            raise PatchInventoryError("patch_inventory_file_state_invalid")
        return {"kind": kind, "path": path, "expected_state": state}
    if kind == "sha256":
        return {
            "kind": kind,
            "path": path,
            "expected_sha256": _normalized_sha256(
                raw.get("expected_sha256"), field="patch_inventory_file_sha256"
            ),
        }
    if kind == "exact_count":
        needle = raw.get("needle")
        expected_count = raw.get("expected_count")
        allow_missing = raw.get("allow_missing_path", False)
        if not isinstance(needle, str) or not needle or len(needle.encode("utf-8")) > 65_536:
            raise PatchInventoryError("patch_inventory_file_needle_invalid")
        if type(expected_count) is not int or expected_count < 0:
            raise PatchInventoryError("patch_inventory_file_exact_count_invalid")
        if type(allow_missing) is not bool or (allow_missing and expected_count != 0):
            raise PatchInventoryError("patch_inventory_file_allow_missing_invalid")
        return {
            "kind": kind,
            "path": path,
            "needle": needle,
            "expected_count": expected_count,
            "allow_missing_path": allow_missing,
        }
    raise PatchInventoryError("patch_inventory_file_kind_invalid")


def _normalize_db_predicate(raw: Mapping[str, Any]) -> dict[str, Any]:
    predicate = str(raw.get("predicate") or "").strip().lower()
    if predicate not in {"table_exists", "column_exists", "index_exists", "row_count"}:
        raise PatchInventoryError("patch_inventory_db_predicate_invalid")
    table = str(raw.get("table") or "").strip()
    if _TABLE_RE.fullmatch(table) is None:
        raise PatchInventoryError("patch_inventory_db_table_invalid")
    normalized: dict[str, Any] = {"kind": "db", "predicate": predicate, "table": table}
    if predicate in {"column_exists", "row_count"} and raw.get("column") is not None:
        column = str(raw.get("column") or "").strip()
        if _IDENTIFIER_RE.fullmatch(column) is None:
            raise PatchInventoryError("patch_inventory_db_column_invalid")
        normalized["column"] = column
    if predicate == "column_exists" and "column" not in normalized:
        raise PatchInventoryError("patch_inventory_db_column_required")
    if predicate == "index_exists":
        index = str(raw.get("index") or "").strip()
        if _IDENTIFIER_RE.fullmatch(index) is None:
            raise PatchInventoryError("patch_inventory_db_index_invalid")
        normalized["index"] = index
    if predicate != "row_count":
        if type(raw.get("expected", True)) is not bool:
            raise PatchInventoryError("patch_inventory_db_expected_invalid")
        normalized["expected"] = bool(raw.get("expected", True))
        return normalized

    comparison = str(raw.get("comparison") or "eq").strip().lower()
    if comparison not in {"eq", "ne", "lt", "lte", "gt", "gte"}:
        raise PatchInventoryError("patch_inventory_db_comparison_invalid")
    expected_count = raw.get("expected_count")
    if type(expected_count) is not int or expected_count < 0 or expected_count > _MAX_COUNT_ROWS:
        raise PatchInventoryError("patch_inventory_db_expected_count_invalid")
    max_rows = raw.get("max_rows", _MAX_COUNT_ROWS)
    if type(max_rows) is not int or max_rows < 1 or max_rows > _MAX_COUNT_ROWS:
        raise PatchInventoryError("patch_inventory_db_max_rows_invalid")
    filters: list[dict[str, Any]] = []
    raw_filters = raw.get("filters", [])
    if not isinstance(raw_filters, list) or len(raw_filters) > _MAX_FILTERS:
        raise PatchInventoryError("patch_inventory_db_filters_invalid")
    for item in raw_filters:
        if not isinstance(item, Mapping):
            raise PatchInventoryError("patch_inventory_db_filter_invalid")
        column = str(item.get("column") or "").strip()
        op = str(item.get("op") or "eq").strip().lower()
        if _IDENTIFIER_RE.fullmatch(column) is None or op not in {
            "eq", "ne", "lt", "lte", "gt", "gte", "is_null", "not_null"
        }:
            raise PatchInventoryError("patch_inventory_db_filter_invalid")
        row: dict[str, Any] = {"column": column, "op": op}
        if op not in {"is_null", "not_null"}:
            value = item.get("value")
            if not isinstance(value, (str, int, float, bool)) and value is not None:
                raise PatchInventoryError("patch_inventory_db_filter_value_invalid")
            row["value"] = value
        filters.append(row)
    normalized.update(
        {
            "comparison": comparison,
            "expected_count": expected_count,
            "max_rows": max_rows,
            "filters": filters,
        }
    )
    return normalized


def _normalize_group(raw: object, *, name: str) -> list[dict[str, Any]]:
    if not isinstance(raw, list) or not raw or len(raw) > _MAX_PREDICATES:
        raise PatchInventoryError(f"patch_inventory_{name}_group_invalid")
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            raise PatchInventoryError(f"patch_inventory_{name}_predicate_invalid")
        kind = str(item.get("kind") or "").strip().lower()
        if kind in {"exact_count", "path_state", "sha256"}:
            out.append(_normalize_file_predicate(item))
        elif kind == "db":
            out.append(_normalize_db_predicate(item))
        else:
            raise PatchInventoryError(f"patch_inventory_{name}_kind_invalid")
    return out


def normalize_catalog(raw: object) -> dict[str, Any] | None:
    if raw in (None, {}):
        return None
    if not isinstance(raw, Mapping) or raw.get("schema") != PATCH_INVENTORY_CATALOG_SCHEMA:
        raise PatchInventoryError("patch_inventory_catalog_schema_invalid")
    revision = raw.get("revision")
    if not isinstance(revision, (str, int)) or isinstance(revision, bool) or not str(revision).strip():
        raise PatchInventoryError("patch_inventory_catalog_revision_invalid")
    catalog_sha = _normalized_sha256(
        raw.get("sha256", raw.get("catalog_sha256")),
        field="patch_inventory_catalog_sha256",
    )
    rescan_revision = raw.get("rescan_revision", "")
    if not isinstance(rescan_revision, (str, int)) or isinstance(rescan_revision, bool):
        raise PatchInventoryError("patch_inventory_rescan_revision_invalid")
    packages = raw.get("patches")
    if not isinstance(packages, list) or len(packages) > _MAX_PATCHES:
        raise PatchInventoryError("patch_inventory_catalog_patches_invalid")
    seen: set[str] = set()
    normalized: list[dict[str, Any]] = []
    for package in packages:
        if not isinstance(package, Mapping):
            raise PatchInventoryError("patch_inventory_package_invalid")
        patch_id = str(package.get("id") or "").strip()
        if not patch_id or len(patch_id) > 160 or patch_id in seen:
            raise PatchInventoryError("patch_inventory_patch_id_invalid")
        seen.add(patch_id)
        fingerprint = _normalized_sha256(
            package.get("package_fingerprint"),
            field="patch_inventory_package_fingerprint",
        )
        applicability = package.get("applicability")
        if not isinstance(applicability, Mapping):
            raise PatchInventoryError("patch_inventory_applicability_invalid")
        versions = applicability.get("mautic_versions")
        install_types = applicability.get("install_types")
        if not isinstance(versions, list) or not versions or not isinstance(install_types, list) or not install_types:
            raise PatchInventoryError("patch_inventory_applicability_invalid")
        normalized_versions = sorted({str(value).strip() for value in versions})
        normalized_types = sorted({str(value).strip().lower() for value in install_types})
        if any(_VERSION_RE.fullmatch(value) is None for value in normalized_versions):
            raise PatchInventoryError("patch_inventory_mautic_version_invalid")
        if any(value not in {"composer", "zip"} for value in normalized_types):
            raise PatchInventoryError("patch_inventory_install_type_invalid")
        detection = package.get("detection")
        if not isinstance(detection, Mapping):
            raise PatchInventoryError("patch_inventory_detection_invalid")
        normalized.append(
            {
                "id": patch_id,
                "enabled": bool(package.get("enabled", True)),
                "package_fingerprint": fingerprint,
                "applicability": {
                    "mautic_versions": normalized_versions,
                    "install_types": normalized_types,
                },
                "detection": {
                    "vulnerable": _normalize_group(detection.get("vulnerable"), name="vulnerable"),
                    "fixed": _normalize_group(detection.get("fixed"), name="fixed"),
                },
            }
        )
    normalized.sort(key=lambda item: item["id"])
    return {
        "schema": PATCH_INVENTORY_CATALOG_SCHEMA,
        "revision": revision,
        "sha256": catalog_sha,
        "rescan_revision": rescan_revision,
        "patches": normalized,
    }


def _applicable(package: Mapping[str, Any], *, mautic_version: str, install_type: str) -> bool:
    applicability = package["applicability"]
    return (
        bool(package.get("enabled", True))
        and str(mautic_version or "").strip() in applicability["mautic_versions"]
        and str(install_type or "").strip().lower() in applicability["install_types"]
    )


def _resolve_relative(root: Path, relative: str) -> Path:
    canonical_root = root.resolve(strict=True)
    path = canonical_root.joinpath(*PurePosixPath(relative).parts)
    resolved = path.resolve(strict=False)
    if canonical_root != resolved and canonical_root not in resolved.parents:
        raise PatchInventoryError("patch_inventory_file_path_escape")
    return path


def _file_evidence(root: Path, predicate: Mapping[str, Any]) -> tuple[bool, dict[str, Any]]:
    path = _resolve_relative(root, str(predicate["path"]))
    kind = str(predicate["kind"])
    regular_file = path.is_file() and not path.is_symlink()
    evidence: dict[str, Any] = {"kind": kind, "path": str(predicate["path"])}
    if kind == "path_state":
        actual = "present" if regular_file else "absent"
        expected = str(predicate["expected_state"])
        evidence.update(expected_state=expected, actual_state=actual, matched=actual == expected)
    elif kind == "sha256":
        if regular_file and path.stat().st_size > _MAX_FILE_BYTES:
            raise PatchInventoryError("patch_inventory_file_too_large")
        actual_sha = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest() if regular_file else ""
        expected_sha = str(predicate["expected_sha256"])
        evidence.update(expected_sha256=expected_sha, actual_sha256=actual_sha, matched=actual_sha == expected_sha)
    else:
        if regular_file and path.stat().st_size > _MAX_FILE_BYTES:
            raise PatchInventoryError("patch_inventory_file_too_large")
        if not regular_file:
            actual_count: int | None = 0 if bool(predicate.get("allow_missing_path")) else None
        else:
            actual_count = path.read_bytes().count(str(predicate["needle"]).encode("utf-8"))
        expected_count = int(predicate["expected_count"])
        evidence.update(
            needle_sha256="sha256:" + hashlib.sha256(str(predicate["needle"]).encode("utf-8")).hexdigest(),
            expected_count=expected_count,
            actual_count=actual_count,
            matched=actual_count == expected_count,
        )
    return bool(evidence["matched"]), evidence


def _table_name(template: str, prefix: str) -> str:
    value = template.replace("{prefix}", str(prefix or ""), 1)
    if _IDENTIFIER_RE.fullmatch(value) is None:
        raise PatchInventoryError("patch_inventory_db_resolved_table_invalid")
    return value


def _comparison(actual: int, operator: str, expected: int) -> bool:
    return {
        "eq": actual == expected,
        "ne": actual != expected,
        "lt": actual < expected,
        "lte": actual <= expected,
        "gt": actual > expected,
        "gte": actual >= expected,
    }[operator]


def _db_evidence(db: MauticDB, predicate: Mapping[str, Any]) -> tuple[bool, dict[str, Any]]:
    table = _table_name(str(predicate["table"]), str(db.cfg.table_prefix or ""))
    kind = str(predicate["predicate"])
    evidence: dict[str, Any] = {"kind": "db", "predicate": kind, "table": table}
    with db._connect() as conn:  # bounded, read-only statements only
        with conn.cursor() as cur:
            if kind == "table_exists":
                cur.execute(
                    "SELECT COUNT(*) AS count FROM information_schema.tables "
                    "WHERE table_schema=DATABASE() AND table_name=%s",
                    (table,),
                )
                actual: object = int((cur.fetchone() or {}).get("count") or 0) > 0
            elif kind == "column_exists":
                column = str(predicate["column"])
                cur.execute(
                    "SELECT COUNT(*) AS count FROM information_schema.columns "
                    "WHERE table_schema=DATABASE() AND table_name=%s AND column_name=%s",
                    (table, column),
                )
                actual = int((cur.fetchone() or {}).get("count") or 0) > 0
                evidence["column"] = column
            elif kind == "index_exists":
                index = str(predicate["index"])
                cur.execute(
                    "SELECT COUNT(*) AS count FROM information_schema.statistics "
                    "WHERE table_schema=DATABASE() AND table_name=%s AND index_name=%s",
                    (table, index),
                )
                actual = int((cur.fetchone() or {}).get("count") or 0) > 0
                evidence["index"] = index
            else:
                clauses: list[str] = []
                values: list[object] = []
                operators = {"eq": "=", "ne": "!=", "lt": "<", "lte": "<=", "gt": ">", "gte": ">="}
                for item in predicate["filters"]:
                    column = str(item["column"])
                    op = str(item["op"])
                    if op == "is_null":
                        clauses.append(f"`{column}` IS NULL")
                    elif op == "not_null":
                        clauses.append(f"`{column}` IS NOT NULL")
                    else:
                        clauses.append(f"`{column}` {operators[op]} %s")
                        values.append(item.get("value"))
                where = " WHERE " + " AND ".join(clauses) if clauses else ""
                max_rows = int(predicate["max_rows"])
                query = (
                    f"SELECT COUNT(*) AS count FROM (SELECT 1 FROM `{table}`{where} "
                    f"LIMIT {max_rows + 1}) AS mcd_patch_inventory_rows"
                )
                cur.execute(query, tuple(values))
                actual = int((cur.fetchone() or {}).get("count") or 0)
                evidence.update(
                    {
                        "actual_count": actual,
                        "comparison": str(predicate["comparison"]),
                        "expected_count": int(predicate["expected_count"]),
                        "bounded": actual <= max_rows,
                    }
                )
                matched = actual <= max_rows and _comparison(
                    actual,
                    str(predicate["comparison"]),
                    int(predicate["expected_count"]),
                )
                evidence["matched"] = matched
                return matched, evidence
    expected = bool(predicate.get("expected", True))
    evidence.update({"actual": actual, "expected": expected, "matched": actual is expected})
    return bool(evidence["matched"]), evidence


def _evaluate_group(
    predicates: Sequence[Mapping[str, Any]],
    *,
    root: Path,
    db: MauticDB | None,
) -> tuple[bool, int, list[dict[str, Any]]]:
    matches = 0
    evidence: list[dict[str, Any]] = []
    for predicate in predicates:
        if predicate["kind"] in {"exact_count", "path_state", "sha256"}:
            matched, row = _file_evidence(root, predicate)
        else:
            if db is None:
                raise PatchInventoryError("patch_inventory_database_unavailable")
            matched, row = _db_evidence(db, predicate)
        matches += int(matched)
        evidence.append(row)
    return matches == len(predicates), matches, evidence


def scan_patch(
    package: Mapping[str, Any],
    *,
    root: Path,
    db: MauticDB | None,
) -> dict[str, Any]:
    vulnerable = package["detection"]["vulnerable"]
    fixed = package["detection"]["fixed"]
    vulnerable_all, vulnerable_matches, vulnerable_evidence = _evaluate_group(vulnerable, root=root, db=db)
    fixed_all, fixed_matches, fixed_evidence = _evaluate_group(fixed, root=root, db=db)
    if fixed_all and vulnerable_matches == 0:
        state = "installed"
    elif vulnerable_all and fixed_matches == 0:
        state = "missing"
    else:
        state = "unknown"
    digest_payload = {
        "id": package["id"],
        "package_fingerprint": package["package_fingerprint"],
        "state": state,
        "vulnerable": vulnerable_evidence,
        "fixed": fixed_evidence,
    }
    return {
        "id": str(package["id"]),
        "package_fingerprint": str(package["package_fingerprint"]),
        "state": state,
        "evidence_digest": _sha256_text(digest_payload),
    }


def _public_observation(value: Mapping[str, Any]) -> dict[str, Any]:
    keys = {
        "schema", "instance_uid", "root", "catalog_revision", "catalog_sha256",
        "status", "complete", "last_known", "observed_at_utc",
        "last_known_observed_at_utc", "scan_error", "patches", "rescan_revision",
        "scan_reason", "dirty",
    }
    return {key: value[key] for key in keys if key in value}


def request_refresh(store: Any, instance_uids: Sequence[str], *, reason: str) -> None:
    current = store.get_runtime_sync(PATCH_INVENTORY_REFRESH_KEY)
    current = current if isinstance(current, Mapping) else {}
    pending = dict(current.get("uids") or {}) if isinstance(current.get("uids"), Mapping) else {}
    for raw_uid in instance_uids:
        uid = str(raw_uid or "").strip()
        if uid:
            pending[uid] = str(reason or "state_change")[:120]
    if pending:
        store.put_runtime_sync(
            PATCH_INVENTORY_REFRESH_KEY,
            {"schema": "mcd-patch-inventory-refresh-v1", "uids": pending, "requested_at_utc": utc_now()},
        )


def request_full_reconciliation_refresh(
    store: Any,
    instance_uids: Sequence[str],
    *,
    reconciliation_day: str | None,
) -> bool:
    """Mark a distributed daily full reconciliation, never an ordinary poll."""
    if reconciliation_day is None:
        return False
    request_refresh(store, instance_uids, reason="daily_full_reconciliation")
    return True


def request_daily_refresh_if_due(
    store: Any,
    instance_uids: Sequence[str],
    *,
    host_key: str,
    now_ts: float,
) -> bool:
    """Stable-line daily reconciliation compatibility with per-host staggering."""
    day = datetime.fromtimestamp(float(now_ts), tz=timezone.utc).strftime("%Y-%m-%d")
    second_of_day = int(float(now_ts)) % 86_400
    stagger = int(hashlib.sha256(str(host_key or "local").encode()).hexdigest()[:8], 16) % 86_400
    previous = store.get_runtime_sync(PATCH_INVENTORY_DAILY_KEY)
    if isinstance(previous, Mapping) and previous.get("day") == day:
        return False
    if second_of_day < stagger:
        return False
    request_refresh(store, instance_uids, reason="daily_full_reconciliation")
    store.put_runtime_sync(
        PATCH_INVENTORY_DAILY_KEY,
        {"day": day, "stagger_sec": stagger, "requested_at_utc": utc_now()},
    )
    return True


def _refresh_reason(store: Any, uid: str) -> str:
    current = store.get_runtime_sync(PATCH_INVENTORY_REFRESH_KEY)
    pending = current.get("uids") if isinstance(current, Mapping) else None
    return str(pending.get(uid) or "") if isinstance(pending, Mapping) else ""


def _consume_refresh(store: Any, uid: str) -> None:
    current = store.get_runtime_sync(PATCH_INVENTORY_REFRESH_KEY)
    if not isinstance(current, Mapping):
        return
    pending = dict(current.get("uids") or {}) if isinstance(current.get("uids"), Mapping) else {}
    pending.pop(uid, None)
    if pending:
        updated = dict(current)
        updated["uids"] = pending
        store.put_runtime_sync(PATCH_INVENTORY_REFRESH_KEY, updated)
    else:
        store.delete_runtime_sync([PATCH_INVENTORY_REFRESH_KEY])


def observe(
    *,
    install: Any,
    mautic_version: str,
    install_type: str,
    catalog_raw: object,
    store: Any,
) -> dict[str, Any] | None:
    uid = str(getattr(install, "instance_uid", "") or getattr(install, "root", "") or "").strip()
    root_value = str(getattr(install, "root", "") or "").strip()
    previous = store.get_runtime_sync(runtime_key(uid))
    previous = previous if isinstance(previous, Mapping) else None
    if catalog_raw in (None, {}) and previous is None:
        return None
    now = utc_now()
    try:
        catalog = normalize_catalog(catalog_raw)
        if catalog is None:
            current = {
                "schema": PATCH_INVENTORY_SCHEMA,
                "instance_uid": uid,
                "root": root_value,
                "catalog_revision": "",
                "catalog_sha256": "",
                "status": "ok",
                "complete": True,
                "last_known": False,
                "patches": [],
                "scan_fingerprints": {},
                "rescan_revision": "",
                "observed_at_utc": now,
                "last_known_observed_at_utc": now,
                "scan_error": None,
                "scan_reason": "catalog_removed",
                "dirty": False,
            }
            store.put_runtime_sync(runtime_key(uid), current)
            _consume_refresh(store, uid)
            return _public_observation(current)
        version = str(mautic_version or "").strip()
        if not version:
            raise PatchInventoryError("patch_inventory_mautic_version_unavailable")
        applicable = [
            package for package in catalog["patches"]
            if _applicable(package, mautic_version=version, install_type=install_type)
        ]
        fingerprints = {package["id"]: package["package_fingerprint"] for package in applicable}
        refresh_reason = _refresh_reason(store, uid)
        previous_fingerprints = dict((previous or {}).get("scan_fingerprints") or {})
        changed_ids = {
            patch_id for patch_id, fingerprint in fingerprints.items()
            if previous_fingerprints.get(patch_id) != fingerprint
        }
        removed_ids = set(previous_fingerprints) - set(fingerprints)
        must_scan = (
            previous is None
            or bool(changed_ids or removed_ids)
            or previous.get("rescan_revision") != catalog["rescan_revision"]
            or previous.get("status") != "ok"
            or bool(refresh_reason)
        )
        if not must_scan:
            if (
                previous.get("catalog_revision") != catalog["revision"]
                or previous.get("catalog_sha256") != catalog["sha256"]
            ):
                current = dict(previous)
                current.update(
                    {
                        "catalog_revision": catalog["revision"],
                        "catalog_sha256": catalog["sha256"],
                        "observed_at_utc": now,
                        "scan_reason": "catalog_identity_refresh",
                        "dirty": False,
                    }
                )
                store.put_runtime_sync(runtime_key(uid), current)
                return _public_observation(current)
            return _public_observation(previous)
        root = application_root(root_value)
        db = MauticDB(install.db) if getattr(install, "db", None) is not None else None
        scan_all = (
            previous is None
            or previous.get("rescan_revision") != catalog["rescan_revision"]
            or previous.get("status") != "ok"
            or bool(refresh_reason)
        )
        previous_patches = {
            str(row.get("id") or ""): dict(row)
            for row in ((previous or {}).get("patches") or [])
            if isinstance(row, Mapping)
        }
        patches = [
            scan_patch(package, root=root, db=db)
            if scan_all or package["id"] in changed_ids or package["id"] not in previous_patches
            else previous_patches[package["id"]]
            for package in applicable
        ]
        current = {
            "schema": PATCH_INVENTORY_SCHEMA,
            "instance_uid": uid,
            "root": root_value,
            "catalog_revision": catalog["revision"],
            "catalog_sha256": catalog["sha256"],
            "status": "ok",
            "complete": True,
            "last_known": False,
            "patches": patches,
            "scan_fingerprints": fingerprints,
            "rescan_revision": catalog["rescan_revision"],
            "observed_at_utc": now,
            "last_known_observed_at_utc": now,
            "scan_error": None,
            "scan_reason": refresh_reason or ("package_fingerprint_change" if previous else "initial"),
            "dirty": False,
        }
    except Exception as exc:
        current = {
            "schema": PATCH_INVENTORY_SCHEMA,
            "instance_uid": uid,
            "root": root_value,
            "catalog_revision": (
                catalog.get("revision", "") if "catalog" in locals() and isinstance(catalog, Mapping) else ""
            ),
            "catalog_sha256": (
                catalog.get("sha256", "") if "catalog" in locals() and isinstance(catalog, Mapping) else ""
            ),
            "status": "error",
            "complete": False,
            "last_known": previous is not None and isinstance(previous.get("patches"), list),
            "scan_fingerprints": (
                fingerprints if "fingerprints" in locals() else dict((previous or {}).get("scan_fingerprints") or {})
            ),
            "rescan_revision": (
                catalog.get("rescan_revision", "") if "catalog" in locals() and isinstance(catalog, Mapping)
                else (previous or {}).get("rescan_revision", "")
            ),
            "observed_at_utc": now,
            "last_known_observed_at_utc": str((previous or {}).get("last_known_observed_at_utc") or ""),
            "scan_error": {"error_type": type(exc).__name__, "message": str(exc)[:300]},
            "scan_reason": _refresh_reason(store, uid) or "scan_retry",
            "dirty": True,
        }
        if previous is not None and isinstance(previous.get("patches"), list):
            current["patches"] = list(previous["patches"])
    store.put_runtime_sync(runtime_key(uid), current)
    if current["status"] == "ok":
        _consume_refresh(store, uid)
    return _public_observation(current)


def operation_may_change_patch_state(reason: str) -> bool:
    value = str(reason or "").strip().lower()
    return any(
        token in value
        for token in (
            "patch", "upgrade", "image-install", "composer-move", "backup-restore",
            "migration", "instance-runtime", "plugins",
        )
    )
