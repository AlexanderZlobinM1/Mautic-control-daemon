"""One published MCC catalog; selection is local, execution uses the v3 engine."""
from __future__ import annotations

import base64
from copy import deepcopy
import hashlib
import json
import re
from typing import Any
from urllib.parse import urlparse
import uuid

from mcd_agent.mautic_patch_plan_v2 import _range_matches
from mcd_agent.mautic_patch_resolution import _contract, _endpoint, _version_tuple, canonical_json_sha256

CATALOG_SCHEMA = "mcc-mautic-patch-catalog-v1"
_EXECUTION_VARIANT_FEATURE = "completed_forward_state_v1"
_EXECUTION_VARIANT_FIELDS = frozenset({"patch_path", "payload", "patch_sha256", "gate", "completed_state"})
_EXECUTION_VARIANT_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,79}$")


class PublicPatchCatalogError(RuntimeError):
    pass


def catalog_url(config: Any) -> str:
    url = _endpoint(config, "/agent/mautic-patches/catalog")
    parsed = urlparse(url)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username or parsed.password or parsed.query or parsed.fragment):
        raise PublicPatchCatalogError("public_patch_catalog_url_invalid")
    return url


def validate_catalog(value: Any, *, expected_sha256: str | None = None) -> dict[str, Any]:
    if (not isinstance(value, dict) or set(value) != {"schema", "revision", "sha256", "records"}
            or value.get("schema") != CATALOG_SCHEMA or not isinstance(value.get("records"), list)):
        raise PublicPatchCatalogError("public_patch_catalog_invalid")
    raw = (json.dumps(value["records"], sort_keys=True, ensure_ascii=True, separators=(",", ":")) + "\n").encode()
    digest = hashlib.sha256(raw).hexdigest()
    if value.get("sha256") != digest or value.get("revision") != hashlib.sha1(raw).hexdigest():
        raise PublicPatchCatalogError("public_patch_catalog_integrity_invalid")
    if expected_sha256 is not None and digest != expected_sha256:
        raise PublicPatchCatalogError("catalog_changed")
    ids = set()
    for row in value["records"]:
        if (not isinstance(row, dict) or not re.fullmatch(r"[A-Z0-9][A-Z0-9-]{2,95}", str(row.get("id", "")))
                or row["id"] in ids or type(row.get("enabled")) is not bool):
            raise PublicPatchCatalogError("public_patch_catalog_record_invalid")
        ids.add(row["id"])
    return deepcopy(value)


def fetch_catalog(config: Any, *, expected_sha256: str | None = None) -> dict[str, Any]:
    # Existing public artifact transport. No MCC credential or per-host selector.
    from mcd_agent.plugins import _fetch_json
    try:
        value = _fetch_json(catalog_url(config), None, timeout_sec=30,
                            fallback_ip=getattr(config, "plugins_repo_fallback_ip", None))
    except Exception as exc:
        raise PublicPatchCatalogError("public_patch_catalog_unavailable") from exc
    return validate_catalog(value, expected_sha256=expected_sha256)


def applicable(record: dict[str, Any], version: str, install_type: str) -> bool:
    target = _version_tuple(version)
    if (target is None or record.get("enabled") is not True or record.get("status") != "active"
            or install_type not in record.get("install_types", [])):
        return False
    # These are the versions selected in the published editor. Legacy trigger,
    # version_ranges/fixed_ranges/mautic_lines fields are not another selector.
    affected = record.get("affected_ranges")
    if not isinstance(affected, list) or not affected:
        return False
    return any(isinstance(item, str) and _range_matches(item, target) for item in affected)


def select_records(catalog: dict[str, Any], *, version: str, install_type: str,
                   patch_ids: list[str] | None = None, phase: str | None = None,
                   trigger: str = "operator_action") -> list[dict[str, Any]]:
    requested = set(patch_ids or [])
    if patch_ids is not None and (not patch_ids or len(requested) != len(patch_ids)):
        raise PublicPatchCatalogError("patch_ids_invalid")
    matches = []
    for row in catalog["records"]:
        if requested and row["id"] not in requested:
            continue
        if not applicable(row, version, install_type):
            continue
        if phase is not None and phase not in row.get("phases", []):
            continue
        if row.get("execution_kind") == "git_patch_v1":
            payload = row.get("payload")
            if not isinstance(payload, str) or hashlib.sha256(payload.encode("utf-8")).hexdigest() != row.get("patch_sha256"):
                raise PublicPatchCatalogError("public_patch_payload_integrity_invalid")
        matches.append(row)
    if requested and {row["id"] for row in matches} != requested:
        raise PublicPatchCatalogError("patch_not_published_enabled_or_compatible")
    selected = {row["id"] for row in matches}
    for row in matches:
        if set(row.get("depends_on", [])) - selected:
            raise PublicPatchCatalogError("patch_dependency_not_selected")
        if set(row.get("conflicts_with", [])) & selected:
            raise PublicPatchCatalogError("patch_selection_conflict")
    return sorted(matches, key=lambda row: (row["phase_order"], row["id"]))


def _effective_record(row: dict[str, Any], contract: dict[str, Any]) -> dict[str, Any]:
    """Overlay one capability-gated execution variant without changing the catalog row.

    The catalog remains one immutable document.  Older agents do not know this
    optional field and therefore execute the base record.  A capable agent must
    validate the whole variant before using any of its bytes or gates; malformed
    variants never silently fall back to the base record.
    """
    variants = row.get("execution_variants")
    if variants is None:
        return row
    if not isinstance(variants, dict) or not variants:
        raise PublicPatchCatalogError("patch_execution_variants_invalid")
    if any(not isinstance(key, str) or not _EXECUTION_VARIANT_KEY_RE.fullmatch(key) for key in variants):
        raise PublicPatchCatalogError("patch_execution_variant_key_invalid")
    selected = variants.get(_EXECUTION_VARIANT_FEATURE)
    if selected is None:
        raise PublicPatchCatalogError("patch_execution_variant_unsupported")
    if contract.get("features", {}).get(_EXECUTION_VARIANT_FEATURE) is not True:
        return row
    if row.get("execution_kind") != "git_patch_v1" or not isinstance(selected, dict):
        raise PublicPatchCatalogError("patch_execution_variant_invalid")
    if set(selected) != _EXECUTION_VARIANT_FIELDS:
        raise PublicPatchCatalogError("patch_execution_variant_fields_invalid")
    effective = deepcopy(row)
    effective.update(deepcopy(selected))
    payload = effective.get("payload")
    patch_path = effective.get("patch_path")
    patch_sha256 = effective.get("patch_sha256")
    if (not isinstance(patch_path, str) or not isinstance(payload, str)
            or not isinstance(patch_sha256, str)
            or hashlib.sha256(payload.encode("utf-8")).hexdigest() != patch_sha256):
        raise PublicPatchCatalogError("public_patch_payload_integrity_invalid")
    return effective


def internal_plan(catalog: dict[str, Any], records: list[dict[str, Any]], *, source_version: str,
                  target_version: str, install_type: str, trigger: str, phase: str,
                  operation: str, run_id: str, execution_context: dict[str, str] | None = None,
                  execution_mode: str = "normal", core_receipt: dict[str, Any] | None = None) -> dict[str, Any]:
    contract = _contract()
    patches, payloads = [], []
    for row in records:
        row = _effective_record(row, contract)
        fields = contract["patch_record_field_allowlists"].get(row.get("execution_kind"))
        if not isinstance(fields, dict):
            raise PublicPatchCatalogError("patch_execution_kind_unsupported")
        allowed = set(fields["required"]) | set(fields["optional"])
        record = {key: deepcopy(value) for key, value in row.items() if key in allowed}
        if row["execution_kind"] == "git_patch_v1":
            record["payload_path"] = row["patch_path"]
            payloads.append(dict(path=row["patch_path"], sha256=row["patch_sha256"],
                content_base64=base64.b64encode(row["payload"].encode("utf-8")).decode("ascii")))
        patches.append(record)
    plan = dict(schema="mcd-mautic-patch-plan-v3", registry_commit=catalog["revision"],
        registry_sha256=catalog["sha256"], source_version=source_version, target_version=target_version,
        install_type=install_type, trigger=trigger, phase=phase, operation=operation,
        run_id=run_id, patches=patches, payloads=payloads)
    if execution_mode != "normal":
        plan["execution_mode"] = execution_mode
        if core_receipt is not None:
            plan["core_receipt"] = dict(core_receipt)
    from mcd_agent.mautic_patch_fact_binding import needs_facts
    if needs_facts(plan):
        if execution_context is None:
            raise PublicPatchCatalogError("cached_patch_execution_context_unavailable")
        plan["execution_context"] = execution_context
    return plan


def resolve_catalog(config: Any, install: Any, *, trigger: str, phase: str, operation: str,
                    run_id: str | None = None, target_version: str | None = None, **_unused) -> dict[str, Any]:
    from mcd_agent.mautic_local_context import cached_local_context
    context = cached_local_context(install)
    source = context["source_version"]
    version = target_version or source
    catalog = fetch_catalog(config)
    records = select_records(catalog, version=version, install_type=install.install_type,
                            phase=None if phase == "dependency_update_preflight" else phase, trigger=trigger)
    if not records:
        return {"status": "noop", "reason": "no_applicable_published_patch"}
    plan = internal_plan(catalog, records, source_version=source, target_version=version,
        install_type=install.install_type, trigger=trigger, phase=phase, operation=operation,
        run_id=run_id or uuid.uuid4().hex,
        execution_context={"instance_uid": install.instance_uid, **{
            key: context["context"][key] for key in ("application_root", "table_prefix")}})
    return dict(status="selected", plan=plan, plan_sha256=canonical_json_sha256(plan),
        catalog_revision=catalog["revision"], catalog_sha256=catalog["sha256"], source="public_catalog")
