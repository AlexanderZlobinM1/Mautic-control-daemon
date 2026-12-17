"""Validation helpers for the single internal MCD patch executor."""
from __future__ import annotations

import hashlib
from pathlib import Path
import importlib.resources
import json
import base64
import re
from typing import Any

from mcd_agent import __version__
from mcd_agent.config import AgentConfig


RESOLUTION_SCHEMA = "mcd-mautic-patch-resolution-v1"
REQUEST_SCHEMA = "mcc-mautic-patch-resolve-v1"
RESPONSE_SCHEMA = "mcc-mautic-patch-resolved-v1"
PLAN_SCHEMA = "mcd-mautic-patch-plan-v3"
EVIDENCE_SCHEMA = "mcd-mautic-patch-evidence-v1"
EVIDENCE_ACCEPTED_SCHEMA = "mcc-mautic-patch-evidence-accepted-v1"

_TRIGGERS = {"daemon_reconcile", "plugin_reload_failure", "upgrade_lifecycle", "operator_action"}
_OPERATIONS = {"status", "verify", "apply", "rollback"}
_PHASES = {
    "before_background_imports",
    "before_cache_warmup",
    "before_campaign_trigger",
    "before_campaign_execution",
    "before_doctrine_migrations",
    "post_source_install",
    "before_plugin_reload",
    "dependency_update_preflight",
    "before_asset_generation",
    "preflight_frontend_assets",
    "legacy_runtime_plugin_repair",
    "image_build_before_packaging",
}
_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
_SHA64_RE = re.compile(r"^[0-9a-f]{64}$")
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:[-+].*)?$")
_MIGRATION_FQCN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\\[A-Za-z_][A-Za-z0-9_]*)+\Z")
_MCC_403_DETAIL_RE = re.compile(r"^[a-z][a-z0-9_]{0,95}$")
_IMPLEMENTED_EXECUTION_KINDS = {"git_patch_v1"}


def _version_tuple(value: str) -> tuple[int, int, int] | None:
    match = _VERSION_RE.fullmatch(str(value).strip())
    if not match:
        return None
    return tuple(int(part) for part in match.groups())


class MauticPatchResolutionError(RuntimeError):
    """The MCC catalog could not safely resolve or record a patch operation."""


def _contract() -> dict[str, Any]:
    path = importlib.resources.files("mcd_agent").joinpath(
        "contracts/mautic-patch-resolution-v1.json"
    )
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MauticPatchResolutionError("resolution_contract_unavailable") from exc
    minimum = value.get("minimum_agent_version")
    if (
        value.get("schema") != RESOLUTION_SCHEMA
        or _version_tuple(str(minimum or "")) is None
        or _version_tuple(__version__) is None
        or _version_tuple(__version__) < _version_tuple(str(minimum))
    ):
        raise MauticPatchResolutionError("resolution_contract_version_mismatch")
    return value


def canonical_json_sha256(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()




def _endpoint(config: AgentConfig, suffix: str) -> str:
    base = str(getattr(config, "mcc_url", "") or "").strip().rstrip("/")
    if not base:
        raise MauticPatchResolutionError("mcc_url_missing")
    if base.endswith("/api/v1"):
        return base + suffix
    return base + "/api/v1" + suffix












def _safe_relative_path(value: Any, *, suffix: str | None = None) -> bool:
    raw = str(value or "")
    if not raw or "\\" in raw or raw.startswith("/") or ":" in raw.split("/", 1)[0]:
        return False
    parts = raw.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return False
    if suffix and not raw.endswith(suffix):
        return False
    return True


def _validate_gates(record: dict[str, Any], source_paths: set[str]) -> None:
    gates = record.get("gate")
    if not isinstance(gates, list) or not gates:
        raise MauticPatchResolutionError("patch_record_gate_invalid")
    groups: set[str] = set()
    for gate in gates:
        if not isinstance(gate, dict):
            raise MauticPatchResolutionError("patch_gate_not_object")
        kind = gate.get("kind")
        group = gate.get("group")
        path = gate.get("path")
        if group not in {"vulnerable", "fixed"} or not _safe_relative_path(path) or path not in source_paths:
            raise MauticPatchResolutionError("patch_gate_context_invalid")
        if kind == "exact_count":
            allowed = {"group", "kind", "path", "needle", "expected_count", "allow_missing_path"}
            count = gate.get("expected_count")
            if (
                set(gate) - allowed
                or not isinstance(gate.get("needle"), str)
                or not gate["needle"]
                or isinstance(count, bool)
                or not isinstance(count, int)
                or count < 0
                or (gate.get("allow_missing_path") is True and count != 0)
                or ("allow_missing_path" in gate and not isinstance(gate["allow_missing_path"], bool))
                or (group == "fixed" and count == 0)
            ):
                raise MauticPatchResolutionError("patch_exact_count_gate_invalid")
        elif kind == "path_state":
            if set(gate) != {"group", "kind", "path", "expected_state"} or gate.get("expected_state") not in {"absent", "present"}:
                raise MauticPatchResolutionError("patch_path_state_gate_invalid")
        elif kind == "sha256":
            if set(gate) != {"group", "kind", "path", "expected_sha256"} or not _SHA64_RE.fullmatch(str(gate.get("expected_sha256", ""))):
                raise MauticPatchResolutionError("patch_sha256_gate_invalid")
        else:
            raise MauticPatchResolutionError("patch_gate_kind_unsupported")
        groups.add(group)
    if groups != {"vulnerable", "fixed"}:
        raise MauticPatchResolutionError("patch_gate_groups_incomplete")
    if record.get("gate_logic") == "vulnerable_exactly_one; fixed_exactly_one; mixed_or_unknown=error" and any(sum(gate["group"] == group for gate in gates) != 1 for group in groups):
        raise MauticPatchResolutionError("patch_gate_exactly_one_cardinality_invalid")


def _validate_legacy_state(value: Any) -> None:
    if value is None:
        return
    if not isinstance(value, dict) or set(value) != {
        "kind", "backup_suffix", "metadata_suffix", "metadata_fields", "expected_marker"
    }:
        raise MauticPatchResolutionError("legacy_state_descriptor_invalid")
    kind = value.get("kind")
    backup_suffix = value.get("backup_suffix")
    metadata_suffix = value.get("metadata_suffix")
    fields = value.get("metadata_fields")
    marker = value.get("expected_marker")
    if kind == "backup_file":
        if not isinstance(backup_suffix, str) or not re.fullmatch(r"\.[A-Za-z0-9._-]{1,80}", backup_suffix):
            raise MauticPatchResolutionError("legacy_state_backup_suffix_invalid")
        if metadata_suffix is not None or fields != {} or marker is not None:
            raise MauticPatchResolutionError("legacy_state_backup_file_shape_invalid")
    elif kind == "backup_file_with_metadata":
        if not isinstance(backup_suffix, str) or not re.fullmatch(r"\.[A-Za-z0-9._-]{1,80}", backup_suffix):
            raise MauticPatchResolutionError("legacy_state_backup_suffix_invalid")
        if not isinstance(metadata_suffix, str) or not re.fullmatch(r"\.[A-Za-z0-9._-]{1,80}", metadata_suffix):
            raise MauticPatchResolutionError("legacy_state_metadata_suffix_invalid")
        required = {"marker", "path", "original_sha256", "applied_sha256"}
        if not isinstance(fields, dict) or set(fields) != required or any(not isinstance(v, str) or not v for v in fields.values()):
            raise MauticPatchResolutionError("legacy_state_metadata_fields_invalid")
        if not isinstance(marker, str) or not marker:
            raise MauticPatchResolutionError("legacy_state_marker_invalid")
    else:
        raise MauticPatchResolutionError("legacy_state_kind_unsupported")


def _validate_doctrine_migrations(value: Any, source_paths: set[str]) -> None:
    if value is None:
        return
    if not isinstance(value, list) or not value or len(value) > 16:
        raise MauticPatchResolutionError("patch_doctrine_migrations_invalid")
    seen_fqcn: set[str] = set()
    seen_paths: set[str] = set()
    required = {"fqcn", "source_path", "table_suffix", "version_column", "encoding"}
    for row in value:
        if not isinstance(row, dict) or set(row) != required:
            raise MauticPatchResolutionError("patch_doctrine_migration_fields_invalid")
        fqcn = row.get("fqcn")
        source_path = row.get("source_path")
        basename = str(fqcn or "").rsplit("\\", 1)[-1]
        if (
            not isinstance(fqcn, str)
            or not _MIGRATION_FQCN_RE.fullmatch(fqcn)
            or len(fqcn.encode("utf-8")) > 1024
            or fqcn in seen_fqcn
            or not _safe_relative_path(source_path)
            or source_path not in source_paths
            or source_path in seen_paths
            or Path(source_path).name != basename + ".php"
            or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", str(row.get("table_suffix", "")))
            or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", str(row.get("version_column", "")))
            or row.get("encoding") != "fqcn_utf8"
        ):
            raise MauticPatchResolutionError("patch_doctrine_migration_invalid")
        seen_fqcn.add(fqcn)
        seen_paths.add(source_path)


def _validate_completed_state(value: Any, source_paths: set[str], doctrine_migrations: Any) -> None:
    """Validate the optional forward-completion branch.

    This is deliberately data-only.  The executor does not know a patch ID,
    table, column, or migration name; the catalog binds those facts to the
    selected source files and the independently observed database.
    """
    if value is None:
        return
    if not isinstance(value, dict) or set(value) != {
        "schema", "source_files", "migrations", "predicates"
    } or value.get("schema") != "mcd-mautic-patch-completed-state-v1":
        raise MauticPatchResolutionError("completed_state_descriptor_invalid")
    source_files = value.get("source_files")
    if not isinstance(source_files, list) or not 1 <= len(source_files) <= 16:
        raise MauticPatchResolutionError("completed_state_source_files_invalid")
    seen_paths: set[str] = set()
    for row in source_files:
        digests = row.get("sha256")
        if isinstance(digests, str):
            digests = [digests]
        if (not isinstance(row, dict) or set(row) != {"path", "sha256"}
                or not _safe_relative_path(row.get("path"))
                or row["path"] not in source_paths or row["path"] in seen_paths
                or not isinstance(digests, list) or not 1 <= len(digests) <= 16
                or len(set(digests)) != len(digests)
                or any(not isinstance(item, str) or not _SHA64_RE.fullmatch(item) for item in digests)):
            raise MauticPatchResolutionError("completed_state_source_file_invalid")
        seen_paths.add(row["path"])
    migrations = value.get("migrations")
    if not isinstance(migrations, list) or not 1 <= len(migrations) <= 16:
        raise MauticPatchResolutionError("completed_state_migrations_invalid")
    seen_migrations: set[str] = set()
    for row in migrations:
        required = {"fqcn", "table_suffix", "version_column", "encoding"}
        if not isinstance(row, dict) or set(row) != required:
            raise MauticPatchResolutionError("completed_state_migration_fields_invalid")
        fqcn = row.get("fqcn")
        if (not isinstance(fqcn, str) or not _MIGRATION_FQCN_RE.fullmatch(fqcn)
                or len(fqcn.encode("utf-8")) > 1024 or fqcn in seen_migrations
                or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", str(row.get("table_suffix", "")))
                or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", str(row.get("version_column", "")))
                or row.get("encoding") != "fqcn_utf8"):
            raise MauticPatchResolutionError("completed_state_migration_invalid")
        seen_migrations.add(fqcn)
    if not isinstance(doctrine_migrations, list) or len(doctrine_migrations) != len(migrations):
        raise MauticPatchResolutionError("completed_state_migration_binding_invalid")
    declared = {
        (row.get("fqcn"), row.get("table_suffix"), row.get("version_column"), row.get("encoding"))
        for row in doctrine_migrations if isinstance(row, dict)
    }
    completed = {(row["fqcn"], row["table_suffix"], row["version_column"], row["encoding"])
                 for row in migrations}
    if len(declared) != len(doctrine_migrations) or declared != completed:
        raise MauticPatchResolutionError("completed_state_migration_binding_invalid")
    migration_paths = {row.get("source_path") for row in doctrine_migrations if isinstance(row, dict)}
    if not migration_paths.issubset(seen_paths):
        raise MauticPatchResolutionError("completed_state_migration_source_unbound")
    try:
        from mcd_agent.mautic_patch_facts import validate_predicates
        validate_predicates(value["predicates"])
    except ValueError as exc:
        raise MauticPatchResolutionError(str(exc)) from exc


def _validate_plan_records(plan: dict[str, Any], contract: dict[str, Any], trigger: str, phase: str) -> None:
    plan_fields = set(contract["plan_fields"])
    if not plan_fields.issubset(plan) or set(plan) - plan_fields - set(contract.get("plan_optional_fields", [])):
        raise MauticPatchResolutionError("patch_plan_fields_invalid")
    from mcd_agent.mautic_patch_fact_binding import validate_context
    try:
        validate_context(plan)
    except ValueError as exc:
        raise MauticPatchResolutionError(str(exc)) from exc
    if plan.get("install_type") not in set(contract["install_types"]):
        raise MauticPatchResolutionError("patch_plan_install_type_invalid")
    if plan.get("trigger") != trigger or plan.get("phase") != phase:
        raise MauticPatchResolutionError("patch_plan_trigger_phase_mismatch")
    if plan.get("operation") not in _OPERATIONS:
        raise MauticPatchResolutionError("patch_plan_operation_invalid")
    patches = plan.get("patches")
    if not isinstance(patches, list) or not patches or len(patches) > 32:
        raise MauticPatchResolutionError("patch_plan_records_invalid")
    payloads = plan.get("payloads")
    if not isinstance(payloads, list):
        raise MauticPatchResolutionError("patch_plan_payloads_invalid")
    payload_by_path: dict[str, dict[str, Any]] = {}
    for payload in payloads:
        if not isinstance(payload, dict) or set(payload) != {"path", "sha256", "content_base64"}:
            raise MauticPatchResolutionError("patch_payload_fields_invalid")
        path = payload.get("path")
        if not _safe_relative_path(path, suffix=".patch") or path in payload_by_path:
            raise MauticPatchResolutionError("patch_payload_path_invalid")
        payload_by_path[path] = payload

    record_ids: set[str] = set()
    used_payload_paths: set[str] = set()
    previous_order = -1
    for record in patches:
        if not isinstance(record, dict):
            raise MauticPatchResolutionError("patch_record_not_object")
        kind = record.get("execution_kind")
        allowlists = contract["patch_record_field_allowlists"].get(kind)
        if not isinstance(allowlists, dict):
            raise MauticPatchResolutionError("patch_execution_kind_unsupported")
        required = set(allowlists["required"])
        optional = set(allowlists["optional"])
        if not required.issubset(record) or set(record) - required - optional:
            raise MauticPatchResolutionError("patch_record_fields_invalid")
        patch_id = record.get("id")
        if not isinstance(patch_id, str) or not re.fullmatch(r"[A-Z0-9][A-Z0-9-]{2,95}", patch_id) or patch_id in record_ids:
            raise MauticPatchResolutionError("patch_record_id_invalid")
        record_ids.add(patch_id)
        triggers = record.get("triggers")
        phases = record.get("phases")
        order = record.get("phase_order")
        if (
            not isinstance(triggers, list)
            or not triggers
            or any(value not in _TRIGGERS for value in triggers)
            or not isinstance(phases, list)
            or not phases
            or any(value not in _PHASES for value in phases)
            or (phase not in phases and not (trigger == "upgrade_lifecycle" and phase == "dependency_update_preflight"))
            or isinstance(order, bool)
            or not isinstance(order, int)
            or not 0 <= order <= 10000
            or order < previous_order
        ):
            raise MauticPatchResolutionError("patch_record_trigger_phase_order_invalid")
        previous_order = order
        if "allow_unknown_version" in record and not isinstance(record["allow_unknown_version"], bool):
            raise MauticPatchResolutionError("patch_unknown_version_flag_invalid")
        _validate_legacy_state(record.get("legacy_state"))
        source_paths = record.get("source_paths", [])
        if kind == "git_patch_v1":
            if "parameters" in record and record["parameters"] != {}:
                raise MauticPatchResolutionError("git_patch_parameters_not_supported")
            if not isinstance(source_paths, list) or not source_paths or any(not isinstance(p, str) or not _safe_relative_path(p) for p in source_paths) or len(set(source_paths)) != len(source_paths):
                raise MauticPatchResolutionError("patch_source_paths_invalid")
            if record.get("gate_logic") not in {
                "vulnerable_all; fixed_all; mixed_or_unknown=error",
                "vulnerable_exactly_one; fixed_exactly_one; mixed_or_unknown=error",
            }:
                raise MauticPatchResolutionError("patch_gate_logic_invalid")
            _validate_gates(record, set(source_paths))
            _validate_doctrine_migrations(record.get("doctrine_migrations"), set(source_paths))
            _validate_completed_state(record.get("completed_state"), set(source_paths), record.get("doctrine_migrations"))
            payload_path = record.get("payload_path")
            if not _safe_relative_path(payload_path, suffix=".patch") or payload_path not in payload_by_path or payload_path in used_payload_paths:
                raise MauticPatchResolutionError("patch_payload_reference_invalid")
            used_payload_paths.add(payload_path)
        else:
            if source_paths or "payload_path" in record:
                raise MauticPatchResolutionError("db_operation_has_file_payload")
            parameters = record.get("parameters")
            if not isinstance(parameters, dict) or set(parameters) != {"table", "column", "predicate", "replacement_json"}:
                raise MauticPatchResolutionError("db_operation_parameters_invalid")
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", str(parameters.get("table", ""))) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", str(parameters.get("column", ""))):
                raise MauticPatchResolutionError("db_operation_identifier_invalid")
            if parameters.get("predicate") != "null_or_empty_or_invalid_json" or not isinstance(parameters.get("replacement_json"), str):
                raise MauticPatchResolutionError("db_operation_value_invalid")
            try:
                json.loads(parameters["replacement_json"])
            except ValueError as exc:
                raise MauticPatchResolutionError("db_operation_replacement_json_invalid") from exc
            if record.get("gate") not in (None, []):
                raise MauticPatchResolutionError("db_operation_gate_unsupported")
    if used_payload_paths != set(payload_by_path):
        raise MauticPatchResolutionError("unreferenced_patch_payload")
