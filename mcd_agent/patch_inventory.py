"""Cached observations of the one published catalog's actual record gates."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
from uuid import uuid4
from typing import Any, Mapping, Sequence

from mcd_agent.db import MauticDB
from mcd_agent.mautic_patch_stage import application_root
from mcd_agent.runtime_descriptor import RuntimeDescriptor, descriptor_for_root
from mcd_agent.instance_uid import canonical_instance_uid


PATCH_INVENTORY_CATALOG_SCHEMA = "mcc-mautic-patch-catalog-v1"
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
    if not pure.parts or "\x00" in path or pure.is_absolute() or ".." in pure.parts or path != pure.as_posix():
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
    from mcd_agent.mautic_patch_public_catalog import validate_catalog
    from mcd_agent.mautic_patch_resolution import canonical_json_sha256
    catalog = validate_catalog(raw)
    if len(catalog["records"]) > _MAX_PATCHES:
        raise PatchInventoryError("patch_inventory_catalog_patches_invalid")
    normalized: list[dict[str, Any]] = []
    for package in catalog["records"]:
        normalized.append({"id": package["id"], "record": package,
            "enabled": package["enabled"], "package_fingerprint": "sha256:" + canonical_json_sha256(package),
            "detection": {group: [
                gate for gate in package.get("gate", []) if isinstance(gate,dict) and gate.get("group") == group]
                for group in ("vulnerable", "fixed")}})
    normalized.sort(key=lambda item: item["id"])
    return {
        "schema": PATCH_INVENTORY_CATALOG_SCHEMA,
        "revision": catalog["revision"],
        "sha256": "sha256:" + catalog["sha256"],
        "rescan_revision": "",
        "patches": normalized,
    }


def _applicable(package: Mapping[str, Any], *, mautic_version: str, install_type: str) -> bool:
    from mcd_agent.mautic_patch_public_catalog import applicable
    return applicable(package["record"], str(mautic_version or ""), str(install_type or "").lower())


def _resolve_relative(root: Path, relative: str) -> Path:
    canonical_root = root.resolve(strict=True)
    path = canonical_root.joinpath(*PurePosixPath(relative).parts)
    resolved = path.resolve(strict=False)
    if canonical_root != resolved and canonical_root not in resolved.parents:
        raise PatchInventoryError("patch_inventory_file_path_escape")
    return path


def _file_probe_key(predicate: Mapping[str, Any]) -> tuple[str, str, str]:
    return predicate["path"], predicate["kind"], predicate.get("needle", "")


# The descriptor selects the app container and its runtime user. Only typed
# measurements leave the container. Package strings are data on stdin.
_CONTAINER_FILE_PROBE = r"""
[$plugins, $console, $limit, $probes] = json_decode(stream_get_contents(STDIN), true, 512, JSON_THROW_ON_ERROR);
$project = realpath(getcwd());
if (!$project || !is_file($console)) exit(2);
$roots = $plugins ? [dirname($plugins)] : [$project, "$project/docroot", "$project/public"];
$roots = array_values(array_filter($roots, static function ($p) use ($project) {
    return realpath($p) === $p && ($p === $project || strpos($p, $project . '/') === 0)
        && is_dir("$p/app") && is_dir("$p/plugins");
}));
if (count($roots) !== 1) exit(2);
$root = $roots[0];
$results = [];
foreach ($probes as [$relative, $kind, $needle]) {
    $path = $root;
    $present = true;
    foreach (explode('/', $relative) as $part) {
        if ($part === '' || $part === '.' || $part === '..') exit(2);
        if (!is_dir($path) || !is_executable($path)) exit(2);
        $path .= '/' . $part;
        if (!file_exists($path) && !is_link($path)) { $present = false; break; }
        $real = realpath($path);
        if ($real === false || strpos($real, $root . '/') !== 0) exit(2);
    }
    $present = $present && is_file($path) && !is_link($path);
    if ($kind === 'path_state') { $results[] = $present ? 'present' : 'absent'; continue; }
    if (!$present) { $results[] = null; continue; }
    $size = filesize($path);
    if ($size === false || $size > $limit) exit(2);
    $bytes = file_get_contents($path, false, null, 0, $limit + 1);
    if ($bytes === false || strlen($bytes) !== $size) exit(2);
    $results[] = $kind === 'sha256' ? 'sha256:' . hash('sha256', $bytes) : substr_count($bytes, $needle);
    unset($bytes);
}
echo json_encode($results, JSON_THROW_ON_ERROR);
"""


def _container_readings(descriptor: RuntimeDescriptor, probes: list[tuple[str, str, str]]) -> dict:
    if not descriptor.has_capability("console"):
        raise PatchInventoryError("patch_inventory_runtime_read_unavailable")
    prefix = descriptor.docker_exec_prefix()
    command = [*prefix[:2], "-i", *prefix[2:-1], "-r", _CONTAINER_FILE_PROBE]
    request = [descriptor.runtime_plugins_path, descriptor.console_path, _MAX_FILE_BYTES, probes]
    try:
        result = subprocess.run(command, input=json.dumps(request), text=True, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, check=True, timeout=60)
        values = json.loads(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise PatchInventoryError("patch_inventory_runtime_read_unavailable") from exc
    if not isinstance(values, list) or len(values) != len(probes):
        raise PatchInventoryError("patch_inventory_runtime_result_invalid")
    for (_, kind, _), value in zip(probes, values):
        if kind == "path_state":
            valid = value in ("present", "absent")
        elif kind == "sha256":
            valid = value is None or isinstance(value, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", value)
        else:
            valid = value is None or type(value) is int and value >= 0
        if not valid:
            raise PatchInventoryError("patch_inventory_runtime_result_invalid")
    return dict(zip(probes, values))


def _file_evidence(root: Path, predicate: Mapping[str, Any], readings=None) -> tuple[bool, dict[str, Any]]:
    kind = str(predicate["kind"])
    if readings is not None:
        actual = readings[_file_probe_key(predicate)]
    else:
        path = _resolve_relative(root, str(predicate["path"]))
        present = path.is_file() and not path.is_symlink()
        if kind == "path_state":
            actual = "present" if present else "absent"
        elif not present:
            actual = None
        elif path.stat().st_size > _MAX_FILE_BYTES:
            raise PatchInventoryError("patch_inventory_file_too_large")
        elif kind == "sha256":
            actual = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
        else:
            actual = path.read_bytes().count(str(predicate["needle"]).encode("utf-8"))
    evidence: dict[str, Any] = {"kind": kind, "path": str(predicate["path"])}
    if kind == "path_state":
        expected = str(predicate["expected_state"])
        evidence.update(expected_state=expected, actual_state=actual, matched=actual == expected)
    elif kind == "sha256":
        actual_sha = actual or ""
        expected_sha = str(predicate["expected_sha256"])
        evidence.update(expected_sha256=expected_sha, actual_sha256=actual_sha, matched=actual_sha == expected_sha)
    else:
        actual_count = 0 if actual is None and predicate.get("allow_missing_path") else actual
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
    readings=None,
) -> tuple[bool, int, list[dict[str, Any]]]:
    matches = 0
    evidence: list[dict[str, Any]] = []
    for predicate in predicates:
        if predicate["kind"] in {"exact_count", "path_state", "sha256"}:
            matched, row = _file_evidence(root, predicate, readings)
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
    readings=None,
) -> dict[str, Any]:
    vulnerable = _normalize_group(package["detection"]["vulnerable"], name="vulnerable")
    fixed = _normalize_group(package["detection"]["fixed"], name="fixed")
    vulnerable_all, vulnerable_matches, vulnerable_evidence = _evaluate_group(vulnerable, root=root, db=db, readings=readings)
    fixed_all, fixed_matches, fixed_evidence = _evaluate_group(fixed, root=root, db=db, readings=readings)
    if fixed_all and vulnerable_matches == 0:
        state = "installed"
    elif vulnerable_all and fixed_matches == 0:
        state = "missing"
    else:
        state = "unknown"
    record = package.get("record") or {}
    typed_evidence = None
    if record.get("preconditions") or record.get("doctrine_migrations"):
        # Reuse MCD's bounded typed observer, not a second SQL implementation.
        from mcd_agent.mautic_patch_facts import ReadOnlyObserver
        predicates = list(record.get("preconditions") or [])
        predicate_count = len(predicates)
        predicates.extend(dict(kind="migration_execution_state", table_suffix=row["table_suffix"],
            version_column=row["version_column"], migration=row["fqcn"], encoding=row["encoding"], expected="executed")
            for row in record.get("doctrine_migrations", []))
        if db is None:
            state = "unknown"
        else:
            connection = db._connect()
            try:
                observation = ReadOnlyObserver(connection, db.cfg.table_prefix).observe(predicates)
            finally:
                connection.close()
            if observation["database_identity"]["database_name"] != db.cfg.name:
                raise PatchInventoryError("patch_inventory_database_binding_mismatch")
            typed_evidence = _sha256_text(observation)
            if state == "installed" and any(not row["matched"] for row in observation["facts"][predicate_count:]):
                state = "missing"
            if state == "missing" and predicate_count and not all(row["matched"] for row in observation["facts"][:predicate_count]):
                state = "unknown"
    digest_payload = {
        "id": package["id"],
        "package_fingerprint": package["package_fingerprint"],
        "state": state,
        "vulnerable": vulnerable_evidence,
        "fixed": fixed_evidence,
        "typed_observation_sha256": typed_evidence,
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


@contextmanager
def _inventory_lock(store, scope):
    # Separate CLI and daemon processes share the same TaskStore. Lock only
    # the affected scan, or the short read/modify/write of the dirty UID map.
    path = getattr(store, "path", None)
    if not isinstance(path, (str, Path)):
        yield
        return
    lock = Path(str(path) + ".patch-" + hashlib.sha256(scope.encode()).hexdigest() + ".lock")
    with lock.open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def request_refresh(store: Any, instance_uids: Sequence[str], *, reason: str) -> None:
    if instance_uids:
        with _inventory_lock(store, "refresh"):
            _mark_refresh(store, instance_uids, reason)


def _mark_refresh(store: Any, instance_uids: Sequence[str], reason: str) -> None:
    current = store.get_runtime_sync(PATCH_INVENTORY_REFRESH_KEY)
    current = current if isinstance(current, Mapping) else {}
    pending = dict(current.get("uids") or {}) if isinstance(current.get("uids"), Mapping) else {}
    generations = dict(current.get("generations") or {})
    for raw_uid in instance_uids:
        uid = str(raw_uid or "").strip()
        if uid:
            pending[uid] = str(reason or "state_change")[:120]
            generations[uid] = uuid4().hex
    if pending:
        store.put_runtime_sync(
            PATCH_INVENTORY_REFRESH_KEY,
            {"schema": "mcd-patch-inventory-refresh-v1", "uids": pending, "generations": generations,
             "requested_at_utc": utc_now()},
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


def _refresh_request(store: Any, uid: str) -> tuple[str, str]:
    current = store.get_runtime_sync(PATCH_INVENTORY_REFRESH_KEY)
    pending = current.get("uids") if isinstance(current, Mapping) else None
    if not isinstance(pending, Mapping) or not pending.get(uid):
        return "", ""
    generation = (current.get("generations") or {}).get(uid) or current.get("requested_at_utc", "")
    return str(pending[uid]), str(generation)


def _consume_refresh(store: Any, uid: str, request: tuple[str, str]) -> None:
    if not request[0]:
        return
    with _inventory_lock(store, "refresh"):
        if _refresh_request(store, uid) == request:
            _remove_refresh(store, uid)


def _remove_refresh(store: Any, uid: str) -> None:
    current = store.get_runtime_sync(PATCH_INVENTORY_REFRESH_KEY)
    if not isinstance(current, Mapping):
        return
    pending = dict(current.get("uids") or {}) if isinstance(current.get("uids"), Mapping) else {}
    pending.pop(uid, None)
    if pending:
        updated = dict(current)
        updated["uids"] = pending
        updated["generations"] = {key: value for key, value in (current.get("generations") or {}).items() if key in pending}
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
    with _inventory_lock(store, "instance:" + uid):
        return _observe(install, mautic_version, install_type, catalog_raw, store, uid)


def _observe(install, mautic_version, install_type, catalog_raw, store, uid):
    root_value = str(getattr(install, "root", "") or "").strip()
    previous = store.get_runtime_sync(runtime_key(uid))
    previous = previous if isinstance(previous, Mapping) and previous.get("root") == root_value else None
    if catalog_raw in (None, {}):
        return _public_observation(previous) if previous else None
    now, refresh = utc_now(), _refresh_request(store, uid)
    catalog, fingerprints, attempt = None, None, None
    try:
        catalog = normalize_catalog(catalog_raw)
        version = str(mautic_version or "").strip()
        if not version:
            raise PatchInventoryError("patch_inventory_mautic_version_unavailable")
        applicable = [package for package in catalog["patches"]
                      if _applicable(package, mautic_version=version, install_type=install_type)]
        fingerprints = {package["id"]: package["package_fingerprint"] for package in applicable}
        attempt = [catalog["sha256"], catalog["revision"], root_value, version, install_type, *refresh]
        if previous and previous.get("status") == "error" and previous.get("scan_attempt") == attempt:
            return _public_observation(previous)
        before = dict((previous or {}).get("scan_fingerprints") or {})
        changed = {key for key, value in fingerprints.items() if before.get(key) != value}
        removed = set(before) - set(fingerprints)
        scan_all = (previous is None or previous.get("status") != "ok" or bool(refresh[0])
                    or previous.get("mautic_version") != version or previous.get("install_type") != install_type)
        if not scan_all and not changed and not removed:
            if previous.get("catalog_sha256") != catalog["sha256"]:
                previous = dict(previous, catalog_revision=catalog["revision"], catalog_sha256=catalog["sha256"],
                                observed_at_utc=now, scan_reason="catalog_identity_refresh")
                store.put_runtime_sync(runtime_key(uid), previous)
            return _public_observation(previous)
        facts = {row["id"]: dict(row) for row in (previous or {}).get("patches", [])}
        to_scan = [package for package in applicable if scan_all or package["id"] in changed or package["id"] not in facts]
        for package in to_scan:
            package["detection"] = {group: _normalize_group(value,name=group)
                                    for group,value in package["detection"].items()}
        probes = list(dict.fromkeys(_file_probe_key(predicate)
            for package in to_scan for group in package["detection"].values() for predicate in group
            if predicate["kind"] in {"path_state", "sha256", "exact_count"}))
        root, readings = Path(root_value), None
        if probes:
            descriptor = descriptor_for_root(root_value)
            if descriptor is not None:
                readings = _container_readings(descriptor, probes)
            elif getattr(install, "runtime", None) == "docker":
                raise PatchInventoryError("patch_inventory_runtime_descriptor_missing")
            else:
                root = application_root(root_value)
        db = MauticDB(install.db) if to_scan and getattr(install, "db", None) is not None else None
        for package in to_scan:
            facts[package["id"]] = scan_patch(package, root=root, db=db, readings=readings)
        patches = [facts[package["id"]] for package in applicable]
        current = dict(schema=PATCH_INVENTORY_SCHEMA, instance_uid=uid, root=root_value,
            catalog_revision=catalog["revision"], catalog_sha256=catalog["sha256"],
            status="ok", complete=len(patches) == len(applicable), last_known=False,
            patches=patches, scan_fingerprints=fingerprints, mautic_version=version, install_type=install_type,
            observed_at_utc=now, last_known_observed_at_utc=now, scan_error=None,
            scan_reason=refresh[0] or ("package_fingerprint_change" if previous else "initial"), dirty=False)
    except Exception as exc:
        current = dict(schema=PATCH_INVENTORY_SCHEMA, instance_uid=uid, root=root_value,
            catalog_revision=catalog["revision"] if catalog else "",
            catalog_sha256=catalog["sha256"] if catalog else "", status="error", complete=False,
            last_known=bool((previous or {}).get("last_known_observed_at_utc")),
            scan_fingerprints=fingerprints if fingerprints is not None else dict((previous or {}).get("scan_fingerprints") or {}),
            observed_at_utc=now, last_known_observed_at_utc=str((previous or {}).get("last_known_observed_at_utc") or ""),
            scan_error={"error_type": type(exc).__name__, "message": str(exc)[:300]},
            scan_reason=refresh[0] or "scan_retry", scan_attempt=attempt, dirty=True,
            patches=list((previous or {}).get("patches") or []))
    store.put_runtime_sync(runtime_key(uid), current)
    if current["status"] == "ok":
        _consume_refresh(store, uid, refresh)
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
