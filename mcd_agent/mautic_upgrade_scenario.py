"""MCD-owned Mautic upgrade scenario adapter.

The standalone scenario is external executable data. MCD verifies and stages
its immutable catalog closure, projects the observed instance facts into the
published typed CLI contract, supervises one process, and forwards its bounded
terminal receipt. Legacy JSON scenarios remain supported for compatibility;
the standalone path does not duplicate their upgrade implementation.
"""

from __future__ import annotations

import hashlib
import base64
import json
import os
import re
import shutil
import tempfile
from urllib.parse import urljoin, urlsplit
from urllib import request as url_request
from pathlib import Path
from typing import Any, Callable, Mapping

from mcd_agent.commercial_portal import canonical_json
from mcd_agent.instance_uid import canonical_instance_uid
from mcd_agent.inventory import InstanceInventory
from mcd_agent.mautic_version_cache import read_mautic_version_evidence_read_only
from mcd_agent.scenario_artifact_store import ScenarioArtifactStore
from mcd_agent.scenario_sync import local_scenario
from mcd_agent.mcc_transport import mcc_request


SCENARIO_SCHEMA = "mcd-mautic-upgrade-scenario-v1"
CONTRACT_VERSION = "1.0"
CAPABILITY_ID = "mautic_upgrade"
COMMAND_ID = "apply"
INPUT_SCHEMA_REF = "portal://mcd/input/mautic-upgrade-apply-v1"
_SHA_RE = re.compile(r"sha256:[0-9a-f]{64}")
_VERSION_RE = re.compile(r"\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?")
_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}")


class MauticUpgradeScenarioError(ValueError):
    """Bounded, secret-free scenario admission failure."""


def _bounded_exception_diagnostic(error: BaseException, *, failed_stage: str) -> dict[str, str]:
    """Expose only a stable, non-secret diagnostic at the scenario boundary."""
    code = getattr(error, "code", None)
    if not isinstance(code, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_.:-]{0,127}", code):
        message = str(error).strip()
        code = message if (
            isinstance(error, ValueError)
            and (message.startswith("self_hosted_mcd_") or message.startswith("mautic_upgrade_"))
            and re.fullmatch(r"[a-z0-9][a-z0-9_.:-]{1,127}", message)
        ) else type(error).__name__
    return {
        "error_code": code[:128],
        "error_type": type(error).__name__[:128],
        "failed_stage": failed_stage,
        "reason": code[:512],
    }


def _standalone_ref(value: Any, code: str) -> tuple[str, str | None]:
    """Normalize a standalone catalog reference and its exact local cache."""
    if isinstance(value, Mapping):
        reference = value.get("reference") or value.get("url") or value.get("path")
        cache = value.get("cache_reference") or value.get("cache")
    else:
        reference = value
        cache = None
    reference = _text(reference, code, 4096)
    if "\x00" in reference or (not Path(reference).is_absolute() and not reference.startswith("https://")):
        raise MauticUpgradeScenarioError(code)
    if cache is not None:
        cache = _text(cache, code, 4096)
        if not Path(cache).is_absolute() or Path(cache).is_symlink():
            raise MauticUpgradeScenarioError(code)
    return reference, cache


def _read_standalone_ref(config: Any, reference: str, cache: str | None, *, label: str) -> tuple[bytes, str]:
    """Read one local or MCC-origin catalog object, with an exact cache fallback."""
    def read_one(value: str) -> tuple[bytes, str]:
        if value.startswith("https://"):
            configured = str(getattr(config, "mcc_url", "") or "").rstrip("/")
            if not configured or (urlsplit(value).scheme, urlsplit(value).netloc) != (urlsplit(configured).scheme, urlsplit(configured).netloc):
                raise MauticUpgradeScenarioError("mautic_upgrade_scenario_catalog_origin_invalid")
            req = mcc_request(value, headers={"Accept": "application/json,application/octet-stream", "Authorization": "Bearer " + str(getattr(config, "mcc_token", "") or "")})
            try:
                with url_request.urlopen(req, timeout=60) as response:
                    return response.read(16 * 1024 * 1024 + 1), value
            except Exception as exc:
                raise MauticUpgradeScenarioError("mautic_upgrade_scenario_catalog_fetch_failed") from exc
        path = Path(value).expanduser()
        if not path.is_absolute() or path.is_symlink() or not path.is_file():
            raise MauticUpgradeScenarioError("mautic_upgrade_scenario_catalog_missing")
        try:
            return path.read_bytes(), str(path)
        except OSError as exc:
            raise MauticUpgradeScenarioError("mautic_upgrade_scenario_catalog_read_failed") from exc

    try:
        return read_one(reference)
    except MauticUpgradeScenarioError:
        if cache:
            return read_one(cache)
        raise


def _standalone_catalog_values(pin: Mapping[str, Any], config: Any) -> tuple[str, str | None, str | None, str | None, str | None, str | None]:
    catalog = pin.get("trusted_catalog") if isinstance(pin.get("trusted_catalog"), Mapping) else {}
    def value(name: str) -> Any:
        return pin.get(name) or catalog.get(name) or getattr(config, "standalone_" + name, None)
    scenario_ref, scenario_cache = _standalone_ref(value("scenario_catalog"), "mautic_upgrade_scenario_catalog_reference_invalid")
    patch_ref, patch_cache = _standalone_ref(value("patch_catalog"), "mautic_upgrade_patch_catalog_reference_invalid")
    zip_value = value("zip_artifact_catalog")
    if zip_value is None:
        return scenario_ref, scenario_cache, patch_ref, patch_cache, None, None
    zip_ref, zip_cache = _standalone_ref(zip_value, "mautic_upgrade_zip_catalog_reference_invalid")
    return scenario_ref, scenario_cache, patch_ref, patch_cache, zip_ref, zip_cache


def _materialize_standalone_catalog(
    config: Any,
    *,
    pin: Mapping[str, Any],
    install_type: str,
) -> tuple[tempfile.TemporaryDirectory[str], Path, Path, Path, Path | None]:
    """Materialize the verified standalone closure for one direct invocation."""
    scenario_ref, scenario_cache, patch_ref, patch_cache, zip_ref, zip_cache = _standalone_catalog_values(pin, config)
    manifest_raw, manifest_source = _read_standalone_ref(config, scenario_ref, scenario_cache, label="scenario catalog")
    if len(manifest_raw) > 16 * 1024 * 1024:
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_catalog_size_invalid")
    try:
        manifest = json.loads(manifest_raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_catalog_invalid") from exc
    if not isinstance(manifest, Mapping) or manifest.get("schema") != "mcc-standalone-scenario-manifest-v1" or manifest.get("publication", {}).get("status") != "published":
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_catalog_invalid")
    entrypoint = manifest.get("entrypoint")
    files = manifest.get("files")
    if not isinstance(entrypoint, Mapping) or not isinstance(files, list) or not files:
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_catalog_closure_invalid")
    entrypoint_rel = str(entrypoint.get("path") or "")
    if not entrypoint_rel:
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_entrypoint_missing")
    stage = tempfile.TemporaryDirectory(prefix="mcd-standalone-scenario-")
    root = Path(stage.name)
    def source_for(relative: str) -> str:
        return urljoin(manifest_source.rsplit("/", 1)[0] + "/", relative) if manifest_source.startswith("https://") else str((Path(manifest_source).parent / relative).resolve())
    entrypoint_path: Path | None = None
    materialized: dict[str, Path] = {}
    try:
        for item in files:
            if not isinstance(item, Mapping):
                raise MauticUpgradeScenarioError("mautic_upgrade_scenario_catalog_file_invalid")
            relative = str(item.get("path") or "")
            path = Path(relative)
            if not relative or path.is_absolute() or ".." in path.parts or len(relative) > 512:
                raise MauticUpgradeScenarioError("mautic_upgrade_scenario_catalog_file_invalid")
            expected_sha = str(item.get("sha256") or "").lower()
            expected_size = item.get("size")
            if not re.fullmatch(r"[0-9a-f]{64}", expected_sha) or type(expected_size) is not int or expected_size < 1 or expected_size > 16 * 1024 * 1024:
                raise MauticUpgradeScenarioError("mautic_upgrade_scenario_catalog_file_invalid")
            raw, _ = _read_standalone_ref(config, source_for(relative), None, label="scenario catalog file")
            if len(raw) != expected_size or hashlib.sha256(raw).hexdigest() != expected_sha:
                raise MauticUpgradeScenarioError("mautic_upgrade_scenario_catalog_file_integrity_invalid")
            destination = root / path
            destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            destination.write_bytes(raw)
            executable = item.get("executable") is True or (
                relative == entrypoint_rel and entrypoint.get("executable") is True
            )
            os.chmod(destination, 0o700 if executable else 0o600)
            materialized[relative] = destination
        entrypoint_path = materialized.get(entrypoint_rel)
        if entrypoint_path is None:
            raise MauticUpgradeScenarioError("mautic_upgrade_scenario_entrypoint_missing")
        pin_path = Path(str(pin.get("artifact_path") or ""))
        if pin_path.is_file() and not pin_path.is_symlink():
            raw_pin = pin_path.read_bytes()
            if raw_pin != entrypoint_path.read_bytes():
                raise MauticUpgradeScenarioError("mautic_upgrade_scenario_entrypoint_binding_mismatch")
        patch_expectation = manifest.get("patch_catalog")
        patch_rel = str(patch_expectation.get("path") or "") if isinstance(patch_expectation, Mapping) else ""
        patch_path = materialized.get(patch_rel)
        if patch_path is None:
            patch_raw, _ = _read_standalone_ref(config, patch_ref, patch_cache, label="patch catalog")
            patch_path = root / "patch-catalog.json"
            patch_path.write_bytes(patch_raw)
            os.chmod(patch_path, 0o600)
        zip_path = None
        if install_type == "zip":
            if zip_ref:
                zip_raw, _ = _read_standalone_ref(config, zip_ref, zip_cache, label="ZIP artifact catalog")
                zip_path = root / "zip-artifact-catalog.json"
                zip_path.write_bytes(zip_raw)
                os.chmod(zip_path, 0o600)
            else:
                candidates = [path for name, path in materialized.items() if name.endswith("zip-artifact-catalog.json")]
                zip_path = candidates[0] if candidates else None
        scenario_path = root / "scenario-catalog.json"
        scenario_path.write_bytes(manifest_raw)
        os.chmod(scenario_path, 0o600)
        return stage, entrypoint_path, scenario_path, patch_path, zip_path
    except Exception:
        stage.cleanup()
        raise


def _text(value: Any, code: str, maximum: int = 512) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise MauticUpgradeScenarioError(code)
    return value.strip()


def _identifier(value: Any, code: str, maximum: int = 256) -> str:
    result = _text(value, code, maximum)
    if not _ID_RE.fullmatch(result):
        raise MauticUpgradeScenarioError(code)
    return result


def _digest(value: Any, code: str) -> str:
    result = _text(value, code, 71).lower()
    if not _SHA_RE.fullmatch(result):
        raise MauticUpgradeScenarioError(code)
    return result


def _version(value: Any, code: str) -> str:
    result = _text(value, code, 96)
    if not _VERSION_RE.fullmatch(result):
        raise MauticUpgradeScenarioError(code)
    return result


def _mapping(value: Any, code: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise MauticUpgradeScenarioError(code)
    return dict(value)


def _canonical_sha(value: Mapping[str, Any]) -> str:
    return "sha256:" + hashlib.sha256(canonical_json(dict(value))).hexdigest()


def _scenario_content_sha(value: Mapping[str, Any]) -> str:
    content = dict(value)
    content.pop("scenario_digest", None)
    return _canonical_sha(content)


def _artifact_pin(value: Any, *, allow_local: bool = False) -> dict[str, Any]:
    pin = _mapping(value, "mautic_upgrade_scenario_artifact_invalid")
    required = {
        "artifact_path", "artifact_grant", "artifact_digest", "artifact_size_bytes",
        "artifact_media_type", "artifact_revision", "artifact_trust_mode",
        "artifact_transport", "trusted_catalog",
    }
    if set(pin) - required - {"upgrade_transition"}:
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_artifact_invalid")
    digest = _digest(pin["artifact_digest"], "mautic_upgrade_scenario_artifact_invalid")
    if not _text(pin["artifact_path"], "mautic_upgrade_scenario_artifact_invalid"):
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_artifact_invalid")
    if not _text(pin["artifact_grant"], "mautic_upgrade_scenario_artifact_invalid"):
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_artifact_invalid")
    if type(pin["artifact_size_bytes"]) is not int or not 1 <= pin["artifact_size_bytes"] <= 16 * 1024 * 1024:
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_artifact_invalid")
    if pin["artifact_media_type"] not in {"application/json", "application/x-sh", "application/x-elf"}:
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_artifact_media_type_invalid")
    revision = _identifier(pin["artifact_revision"], "mautic_upgrade_scenario_artifact_invalid")
    local_pin = pin["artifact_trust_mode"] == "local_file" and pin["artifact_transport"] == "local_file"
    if local_pin and not allow_local:
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_artifact_transport_invalid")
    if not local_pin and (pin["artifact_trust_mode"] != "mcc_catalog_sha256" or pin["artifact_transport"] != "mcc_authenticated_api"):
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_artifact_transport_invalid")
    catalog = _mapping(pin["trusted_catalog"], "mautic_upgrade_scenario_catalog_invalid")
    required_catalog = {"source", "transport", "status", "revision", "artifact_digest"}
    optional_catalog = {
        "execution_contract", "scenario_catalog", "scenario_cache", "patch_catalog",
        "patch_cache", "zip_artifact_catalog", "zip_artifact_cache", "target_version",
        "upgrade_transition",
    }
    if (
        not required_catalog.issubset(catalog)
        or set(catalog) - required_catalog - optional_catalog
        or catalog["source"] != ("local" if local_pin else "mcc")
        or catalog["transport"] != ("local_file" if local_pin else "mcc_authenticated_api")
        or catalog["status"] != "active"
        or catalog["revision"] != revision
        or catalog["artifact_digest"] != digest
    ):
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_catalog_invalid")
    if catalog.get("execution_contract") is not None and catalog.get("execution_contract") != "standalone-cli-v1":
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_catalog_invalid")
    for key in optional_catalog - {"execution_contract", "target_version", "upgrade_transition"}:
        if key in catalog:
            _standalone_ref(catalog[key], "mautic_upgrade_scenario_catalog_reference_invalid")
    if "upgrade_transition" in catalog and not isinstance(catalog["upgrade_transition"], Mapping):
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_transition_invalid")
    if "upgrade_transition" in pin and not isinstance(pin["upgrade_transition"], Mapping):
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_transition_invalid")
    return {
        **pin,
        "artifact_digest": digest,
        "artifact_revision": revision,
    }


def _scenario_store(config: Any, instance_uid: str = "") -> ScenarioArtifactStore:
    state_path = Path(str(getattr(config, "state_db_path", "") or "")).expanduser()
    if not state_path.is_absolute() or not state_path.name:
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_state_path_invalid")
    root = state_path.resolve().parent / "scenario-artifacts"
    if instance_uid:
        root = root / _identifier(instance_uid, "mautic_upgrade_scenario_instance_invalid")
    return ScenarioArtifactStore(root)


def _install_for_uid(config: Any, instance_uid: str) -> Any:
    """Resolve the stable UID from the current registered local inventory.

    A manually registered instance is already an authoritative current MCD
    instance. Re-running filesystem discovery here can legitimately omit it
    (for example, before vhost/domain discovery) and must not invalidate the
    standard UID-only command path.
    """
    state_path = Path(str(getattr(config, "state_db_path", "") or "")).expanduser()
    if not state_path.is_absolute() or not state_path.name or not state_path.is_file():
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_state_path_invalid")
    inventory = InstanceInventory(str(state_path))
    try:
        installs = inventory.list_instances()
    finally:
        inventory.conn.close()
    matches = [
        item
        for item in installs
        if canonical_instance_uid(str(getattr(item, "instance_uid", ""))) == instance_uid
    ]
    if len(matches) != 1:
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_instance_not_current")
    return matches[0]


def _resolve_scenario(
    config: Any,
    *,
    instance_uid: str,
    application_root: str,
    resolver: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None,
    allow_local: bool = False,
) -> tuple[str, str, dict[str, Any], str]:
    evidence = read_mautic_version_evidence_read_only(application_root)
    source_version = str(evidence.get("version") or "").strip()
    if not source_version or str(evidence.get("source") or "") != "static_metadata":
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_source_version_unavailable")
    # Corporate MCC delivers executable scenario packages through the normal
    # state-push control response.  They are host-wide catalog objects, not
    # per-command JSON envelopes and therefore do not use the old per-instance
    # ScenarioArtifactStore.
    runtime_item = local_scenario(config, "mautic-upgrade")
    if runtime_item is not None:
        return (
            str(runtime_item["id"]),
            str(runtime_item["version"]),
            dict(runtime_item["pin"]),
            source_version,
        )
    local_store = _scenario_store(config, instance_uid)
    local = local_store.read_current()
    local_result: tuple[str, str, dict[str, Any], str] | None = None
    if local is not None:
        active, raw = local
        try:
            document = json.loads(raw.decode("utf-8"))
            if not isinstance(document, Mapping):
                raise ValueError("document")
            local_id = _identifier(document.get("scenario_id"), "mautic_upgrade_scenario_local_invalid")
            local_revision = _identifier(document.get("scenario_revision"), "mautic_upgrade_scenario_local_invalid")
            if document.get("instance_uid") != instance_uid or document.get("application_root") != application_root:
                raise MauticUpgradeScenarioError("mautic_upgrade_scenario_local_binding_mismatch")
            digest = _digest(active.get("digest"), "mautic_upgrade_scenario_local_invalid")
            local_pin = {
                "artifact_path": str(local_store.objects / digest[7:]),
                "artifact_grant": "local",
                "artifact_digest": digest,
                "artifact_size_bytes": int(active["size_bytes"]),
                "artifact_media_type": "application/json",
                "artifact_revision": local_revision,
                "artifact_trust_mode": "local_file",
                "artifact_transport": "local_file",
                "trusted_catalog": {
                    "source": "local",
                    "transport": "local_file",
                    "status": "active",
                    "revision": local_revision,
                    "artifact_digest": digest,
                },
            }
            local_result = (local_id, local_revision, local_pin, source_version)
        except (MauticUpgradeScenarioError, KeyError, TypeError, ValueError, UnicodeDecodeError, json.JSONDecodeError):
            local_result = None

    if resolver is None:
        if local_result is not None:
            return local_result
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_resolver_unavailable")
    try:
        result = resolver(
            {
                "operation": "mautic-upgrade",
                "instance_uid": instance_uid,
                "source_version": source_version,
            }
        )
    except Exception:
        if local_result is not None:
            return local_result
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_resolve_failed")
    resolved = _mapping(result, "mautic_upgrade_scenario_resolution_invalid")
    if resolved.get("status") not in {"matched", "succeeded"}:
        if local_result is not None:
            return local_result
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_not_available")
    scenario_id = _identifier(resolved.get("scenario_id"), "mautic_upgrade_scenario_resolution_invalid")
    scenario_revision = _identifier(resolved.get("scenario_revision"), "mautic_upgrade_scenario_resolution_invalid")
    pin = _artifact_pin(resolved.get("scenario_artifact"), allow_local=allow_local)
    return scenario_id, scenario_revision, pin, source_version


def _latest_upgrade_target(config: Any, source_version: str) -> str:
    from mcd_agent.mautic_upgrade import _latest_same_branch

    target = _latest_same_branch(config, source_version)
    if not target:
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_target_unavailable")
    return str(target)


def _standalone_requested_target(job: Mapping[str, Any]) -> str:
    value = job.get("input")
    if not isinstance(value, Mapping) or "target" not in value:
        return ""
    target = value.get("target")
    if not isinstance(target, str):
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_target_invalid")
    return target.strip()


def _validate_standalone_target(
    config: Any,
    *,
    source_version: str,
    target_version: str,
    requested: bool,
    allow_cross_line: bool = False,
) -> str:
    """Validate the exact target before staging or executing the scenario."""
    target = str(target_version or "").strip()
    if re.fullmatch(r"\d+\.\d+\.\d+", target) is None:
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_target_not_stable")
    from mcd_agent.mautic_upgrade import _available_targets, _branch_key, _parse_semver

    if not allow_cross_line and _branch_key(source_version) != _branch_key(target):
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_target_line_mismatch")
    if _parse_semver(target) <= _parse_semver(source_version):
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_target_not_forward")
    if requested:
        available = _available_targets(config)
        if target not in available or not str(available.get(target) or "").strip():
            raise MauticUpgradeScenarioError("mautic_upgrade_scenario_target_unavailable")
    return target


def _upgrade_transition(pin: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """Return the immutable cross-line selector metadata, when published."""
    catalog = pin.get("trusted_catalog") if isinstance(pin.get("trusted_catalog"), Mapping) else {}
    for owner in (pin, catalog):
        value = owner.get("upgrade_transition") if isinstance(owner, Mapping) else None
        if value is not None:
            return value if isinstance(value, Mapping) else None
    return None


def _transition_status(value: Any, *, accepted: set[str], code: str) -> None:
    if not isinstance(value, Mapping):
        raise MauticUpgradeScenarioError(code)
    status = str(value.get("status") or "").strip().lower()
    if status not in accepted:
        raise MauticUpgradeScenarioError(code)


def _transition_target_entry(matrix: Mapping[str, Any], target: str) -> Mapping[str, Any] | None:
    entries = matrix.get("targets")
    if entries is None:
        entries = matrix.get("edges")
    if entries is None:
        entries = matrix.get("compatible_targets")
    if isinstance(entries, Mapping):
        value = entries.get(target)
        if isinstance(value, Mapping):
            return value
        if value in {True, "compatible", "ready", "published"}:
            return {"status": "compatible"}
        return None
    if isinstance(entries, list):
        for value in entries:
            if isinstance(value, str) and value == target:
                return {"status": "compatible"}
            if isinstance(value, Mapping) and str(value.get("target_version") or value.get("target") or "") == target:
                return dict(value)
    return None


def _validate_cross_line_transition(
    *,
    config: Any,
    pin: Mapping[str, Any],
    source_version: str,
    target_version: str,
) -> None:
    """Require published scenario, matrix edge and a bound successful preflight."""
    transition = _upgrade_transition(pin)
    if transition is None:
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_standalone_scenario_unavailable")
    if not _standalone_contract_enabled(pin, config):
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_standalone_scenario_unavailable")

    scenario = transition.get("scenario") or transition.get("standalone_scenario")
    if scenario is not None:
        _transition_status(scenario, accepted={"published", "active", "verified", "ready"}, code="mautic_upgrade_scenario_standalone_scenario_blocked")
        scenario_revision = str(scenario.get("revision") or "").strip()
        scenario_digest = str(scenario.get("artifact_digest") or "").strip()
        if not scenario_revision or (scenario_digest and _digest(scenario_digest, "mautic_upgrade_scenario_standalone_scenario_invalid") != str(pin.get("artifact_digest") or "")):
            raise MauticUpgradeScenarioError("mautic_upgrade_scenario_standalone_scenario_invalid")

    matrix = transition.get("matrix") or transition.get("compatibility_matrix")
    if not isinstance(matrix, Mapping):
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_compatibility_matrix_missing")
    matrix_status = str(matrix.get("status") or "active").strip().lower()
    if matrix_status not in {"active", "published", "verified", "ready"}:
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_compatibility_matrix_blocked")
    from mcd_agent.mautic_upgrade import _branch_key
    source_line = matrix.get("source_line")
    if not source_line or str(source_line).strip() != _branch_key(source_version):
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_compatibility_matrix_blocked")
    entry = _transition_target_entry(matrix, target_version)
    if entry is None:
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_compatibility_matrix_blocked")
    entry_status = str(entry.get("status") or "").strip().lower()
    if entry_status not in {"compatible", "published", "verified", "ready"}:
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_compatibility_matrix_blocked")
    asset = entry.get("asset") or entry.get("assets")
    if asset is not None:
        _transition_status(asset, accepted={"published", "active", "verified", "ready"}, code="mautic_upgrade_scenario_asset_blocked")

    preflight = entry.get("preflight") or transition.get("preflight") or transition.get("upgrade_preflight")
    if not isinstance(preflight, Mapping):
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_preflight_missing")
    _transition_status(preflight, accepted={"ready", "succeeded", "passed", "pass"}, code="mautic_upgrade_scenario_preflight_blocked")
    if str(preflight.get("source_version") or "") != source_version:
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_preflight_binding_invalid")
    if str(preflight.get("target_version") or "") != target_version:
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_preflight_binding_invalid")


def _cross_line_upgrade_target(config: Any, *, pin: Mapping[str, Any], source_version: str) -> str:
    """Select the first published next-line target, then validate its evidence."""
    from mcd_agent.mautic_upgrade import _available_targets, _branch_key, _parse_semver

    available = _available_targets(config)
    candidates = sorted(
        (
            str(version),
            str(url or "").strip(),
        )
        for version, url in available.items()
        if re.fullmatch(r"\d+\.\d+\.\d+", str(version))
        and _parse_semver(str(version)) > _parse_semver(source_version)
        and _branch_key(source_version) != _branch_key(str(version))
        and str(url or "").strip()
    )
    if not candidates:
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_target_unavailable")
    target = candidates[0][0]
    _validate_cross_line_transition(config=config, pin=pin, source_version=source_version, target_version=target)
    return _validate_standalone_target(
        config,
        source_version=source_version,
        target_version=target,
        requested=False,
        allow_cross_line=True,
    )


def _resolve_standalone_target(
    config: Any,
    *,
    pin: Mapping[str, Any],
    source_version: str,
    requested_target: str,
) -> str:
    if requested_target:
        return _validate_standalone_target(
            config,
            source_version=source_version,
            target_version=requested_target,
            requested=True,
        )
    try:
        target = _latest_upgrade_target(config, source_version)
        return _validate_standalone_target(
            config,
            source_version=source_version,
            target_version=target,
            requested=False,
        )
    except MauticUpgradeScenarioError:
        return _cross_line_upgrade_target(config, pin=pin, source_version=source_version)


def _standalone_contract_enabled(pin: Mapping[str, Any], config: Any) -> bool:
    catalog = pin.get("trusted_catalog") if isinstance(pin.get("trusted_catalog"), Mapping) else {}
    return str(pin.get("execution_contract") or catalog.get("execution_contract") or getattr(config, "standalone_scenario_contract", "") or "") == "standalone-cli-v1"


def _standalone_health_url(config: Any, install: Any) -> str:
    value = str(getattr(install, "health_url", "") or getattr(config, "standalone_health_url", "") or "").strip()
    if value:
        return value
    domain = str(getattr(install, "primary_domain", "") or "").strip()
    if domain:
        return "https://" + domain.rstrip("/") + "/s/login"
    raise MauticUpgradeScenarioError("mautic_upgrade_scenario_health_url_unavailable")


def _standalone_cli_argv(
    *,
    entrypoint: Path,
    install: Any,
    source_version: str,
    target_version: str,
    scenario_catalog: Path,
    patch_catalog: Path,
    run_as_user: str,
    php_bin: str,
    composer_bin: str,
    health_url: str,
    run_id: str,
    zip_artifact_catalog: Path | None,
) -> list[str]:
    argv = [
        str(entrypoint),
        "--root", str(install.root),
        "--source-version", source_version,
        "--target-version", target_version,
        "--scenario-catalog", str(scenario_catalog),
        "--patch-catalog", str(patch_catalog),
        "--run-as-user", run_as_user,
        "--php-bin", php_bin,
        "--health-url", health_url,
        "--run-id", run_id,
    ]
    if composer_bin:
        argv.extend(["--composer-bin", composer_bin])
    if zip_artifact_catalog is not None:
        argv.extend(["--zip-artifact-catalog", str(zip_artifact_catalog)])
    return argv


def _run_standalone_cli_scenario(
    *,
    config: Any,
    install: Any,
    instance_uid: str,
    scenario_id: str,
    scenario_revision: str,
    pin: Mapping[str, Any],
    source_version: str,
    job: Mapping[str, Any],
) -> Mapping[str, Any]:
    """Adapt MCD's observed instance facts to the standalone CLI contract."""
    from mcd_agent.install_type import detect_install_type
    from mcd_agent.commercial_self_hosted import ExternalProcessPolicy, RunnerExecutionError, RunnerTimeoutError

    install_type = detect_install_type(str(install.root))
    requested_target = _standalone_requested_target(job)
    try:
        target_version = _resolve_standalone_target(
            config,
            pin=pin,
            source_version=source_version,
            requested_target=requested_target,
        )
    except MauticUpgradeScenarioError as exc:
        return {
            "status": "failed",
            "reason": str(exc),
            "requested_target": requested_target,
            "resolved_target": requested_target if requested_target else "",
            "scenario": {"id": scenario_id, "revision": scenario_revision, "artifact_digest": pin["artifact_digest"]},
        }
    php_bin = str(getattr(install, "runtime_php_bin", "") or getattr(config, "php_bin", "") or "php")
    run_as_user = str(getattr(install, "runtime_user", "") or getattr(config, "mautic_run_as_user", "") or "www-data")
    composer_bin = str(getattr(install, "composer_bin", "") or getattr(config, "composer_bin", "") or shutil.which("composer") or "")
    run_id = str(job.get("job_id") or job.get("command_id") or "scenario")
    health_url = _standalone_health_url(config, install)
    stage, entrypoint, scenario_catalog, patch_catalog, zip_artifact_catalog = _materialize_standalone_catalog(config, pin=pin, install_type=install_type)
    try:
        argv = _standalone_cli_argv(
            entrypoint=entrypoint,
            install=install,
            source_version=source_version,
            target_version=target_version,
            scenario_catalog=scenario_catalog,
            patch_catalog=patch_catalog,
            run_as_user=run_as_user,
            php_bin=php_bin,
            composer_bin=composer_bin if install_type == "composer" else "",
            health_url=health_url,
            run_id=run_id,
            zip_artifact_catalog=zip_artifact_catalog if install_type == "zip" else None,
        )
        runner = ExternalProcessPolicy([], timeout_sec=int(getattr(config, "command_timeout_sec", 1800) or 1800))
        try:
            runner_result = runner.run_typed_cli(argv=argv, cwd=str(install.root))
        except (RunnerExecutionError, RunnerTimeoutError) as exc:
            failure: dict[str, Any] = {"status": "failed"}
            if isinstance(getattr(exc, "result", None), Mapping):
                failure.update({
                    key: str(value)[:256]
                    for key, value in exc.result.items()
                    if key in {"error_code", "failed_stage", "error_type", "reason"} and isinstance(value, str)
                })
            failure.setdefault("error_code", str(getattr(exc, "code", "mautic_upgrade_scenario_runner_failed"))[:128])
            failure.setdefault("error_type", "standalone_cli_failure")
            return {
                "status": "failed",
                "reason": failure.get("reason") or failure["error_code"],
                "requested_target": requested_target,
                "resolved_target": target_version,
                "scenario": {"id": scenario_id, "revision": scenario_revision, "artifact_digest": pin["artifact_digest"]},
                "runner": failure,
            }
        except Exception as exc:
            failure = {"status": "failed", **_bounded_exception_diagnostic(exc, failed_stage="standalone_runner")}
            return {
                "status": "failed",
                "reason": failure["error_code"],
                "requested_target": requested_target,
                "resolved_target": target_version,
                "scenario": {"id": scenario_id, "revision": scenario_revision, "artifact_digest": pin["artifact_digest"]},
                "runner": failure,
            }
        receipt = runner_result.get("runner") if isinstance(runner_result, Mapping) else {}
        return {
            "status": "succeeded",
            "requested_target": requested_target,
            "resolved_target": target_version,
            "scenario": {"id": scenario_id, "revision": scenario_revision, "artifact_digest": pin["artifact_digest"]},
            "instance_uid": instance_uid,
            "application_root": str(install.root),
            "runner": runner_result,
            "standalone_receipt": receipt,
            "patch": {
                "status": "scenario_owned",
                "selected": receipt.get("selected_patches", []) if isinstance(receipt, Mapping) else [],
                "outcomes": receipt.get("patch_outcomes", []) if isinstance(receipt, Mapping) else [],
            },
            "cache_clear": receipt.get("cache_clear", {"status": "scenario_owned"}) if isinstance(receipt, Mapping) else {"status": "scenario_owned"},
            "final_version": {"version": receipt.get("target_version"), "source": "standalone_receipt"} if isinstance(receipt, Mapping) else {},
            "inventory_rescan": receipt.get("inventory_rescan", {"status": "not_applicable", "reason": "standalone_executor"}) if isinstance(receipt, Mapping) else {"status": "not_applicable", "reason": "standalone_executor"},
        }
    finally:
        stage.cleanup()


def _external_scenario_context(
    *,
    config: Any,
    install: Any,
    instance_uid: str,
    scenario_id: str,
    scenario_revision: str,
    artifact_digest: str,
    source_version: str,
    target_version: str,
    install_type: str,
    run_id: str,
    patch_context: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build only observed host/application facts for the generic runner."""
    from mcd_agent.commercial_detector import (
        applicability_facts_digest,
        read_normalized_applicability_facts,
    )

    capabilities = ["package_manager.query"]
    facts = read_normalized_applicability_facts(
        target_kind="existing_server",
        capabilities=capabilities,
    )
    php_bin = str(getattr(install, "runtime_php_bin", "") or getattr(config, "php_bin", "") or "php")
    run_as_user = str(getattr(install, "runtime_user", "") or getattr(config, "mautic_run_as_user", "") or "www-data")
    composer = str(getattr(config, "composer_bin", "") or shutil.which("composer") or "/usr/local/bin/composer")
    php_version = "8.4"
    match = re.search(r"php(?:/|)(\d+\.\d+)", php_bin)
    if match:
        php_version = match.group(1)
    job_id = f"mautic-upgrade-scenario-{run_id}"
    binding = {
        "job_id": job_id,
        "request_id": job_id,
        "command_id": "apply",
        "idempotency_key": job_id,
    }
    scenario_binding = {
        "scenario_id": scenario_id,
        "revision": scenario_revision,
        "artifact_revision": scenario_revision,
        "artifact_digest": artifact_digest,
    }
    target_label = target_version or "scenario"
    parameters = {
        "run_id": run_id,
        "transition_id": f"mautic-{source_version}-to-{target_label}-{install_type}",
        "instance_uid": instance_uid,
        "root": str(install.root),
        "console_path": str(install.console_path),
        "php_bin": php_bin,
        "run_as_user": run_as_user,
        "source_version": source_version,
        "target_version": target_version,
        "install_type": install_type,
        "composer_bin": composer,
        "runtime_php": php_version,
    }
    if patch_context is not None:
        parameters.update(dict(patch_context))
    context = {
        "schema": "mcd-scenario-executable-context-v1",
        "contract_version": "1.0",
        "job": binding,
        "scenario": scenario_binding,
        "applicability": {"facts_digest": applicability_facts_digest(facts)},
        "parameters": parameters,
        "secret_references": [],
    }
    return context, facts


def _run_external_scenario(
    *,
    config: Any,
    install: Any,
    instance_uid: str,
    scenario_id: str,
    scenario_revision: str,
    pin: Mapping[str, Any],
    source_version: str,
    job: Mapping[str, Any],
    inventory_rescan: Callable[[], Any] | None,
) -> Mapping[str, Any]:
    """Run an MCC-delivered executable scenario through the shared MCD runner."""
    if _standalone_contract_enabled(pin, config):
        return _run_standalone_cli_scenario(
            config=config,
            install=install,
            instance_uid=instance_uid,
            scenario_id=scenario_id,
            scenario_revision=scenario_revision,
            pin=pin,
            source_version=source_version,
            job=job,
        )
    input_value = job.get("input")
    if isinstance(input_value, Mapping) and "target" in input_value:
        return {"status": "failed", "reason": "mautic_upgrade_scenario_target_unsupported"}
    # The executable scenario is authoritative for its own upgrade steps.  A
    # target is needed only to resolve the optional MCC patch plan; a missing
    # MCC connection/catalog must not prevent a verified local scenario from
    # running offline.
    target_version = ""
    if str(getattr(config, "mcc_url", "") or "").strip():
        try:
            target_version = _latest_upgrade_target(config, source_version)
        except MauticUpgradeScenarioError:
            target_version = ""
    from mcd_agent.install_type import detect_install_type
    from mcd_agent.commercial_self_hosted import (
        ExternalProcessPolicy,
        RunnerExecutionError,
        RunnerTimeoutError,
        default_scenario_runner_argv,
    )

    install_type = detect_install_type(str(install.root))
    selected = (
        _resolve_patch_plan(
            config,
            install,
            source=source_version,
            target=target_version,
            mode=install_type,
        )
        if target_version
        else None
    )
    patch_cache = None
    patch = None
    patch_context = None
    if selected is not None:
        plan = _mapping(selected.get("plan"), "mautic_upgrade_scenario_patch_plan_invalid")
        patch = {
            "catalog_revision": str(selected.get("catalog_revision") or ""),
            "catalog_sha256": "sha256:" + str(selected.get("catalog_sha256") or ""),
            "plan_sha256": "sha256:" + str(selected.get("plan_sha256") or ""),
            "run_id": str(plan.get("run_id") or ""),
            "plan": plan,
        }
        patch_cache = _stage_patch_plan(config, instance_uid, selected)
        try:
            from mcd_agent.mautic_patch_stage import application_root
            patch_application_root = str(application_root(str(install.root)))
        except RuntimeError as exc:
            raise MauticUpgradeScenarioError("mautic_upgrade_scenario_patch_root_invalid") from exc
        patch_context = {
            "patch_plan_file": patch_cache["plan_file"],
            "patch_plan_sha256": patch_cache["plan_sha256"],
            "patch_run_id": patch_cache["run_id"],
            "patch_application_root": patch_application_root,
        }
    run_id = str(job.get("job_id") or job.get("command_id") or "scenario")
    context, facts = _external_scenario_context(
        config=config,
        install=install,
        instance_uid=instance_uid,
        scenario_id=scenario_id,
        scenario_revision=scenario_revision,
        artifact_digest=str(pin["artifact_digest"]),
        source_version=source_version,
        target_version=target_version,
        install_type=install_type,
        run_id=run_id,
        patch_context=patch_context,
    )
    runner = ExternalProcessPolicy(
        default_scenario_runner_argv(),
        timeout_sec=int(getattr(config, "command_timeout_sec", 1800) or 1800),
    )
    try:
        runner_result = runner.run(
            artifact=Path(str(pin["artifact_path"])).read_bytes(),
            job={
                "job_id": context["job"]["job_id"],
                "scenario": context["scenario"],
                "scenario_artifact": dict(pin),
            },
            facts=facts,
            context=context,
        )
    except Exception as exc:
        reason = str(getattr(exc, "code", "mautic_upgrade_scenario_runner_failed"))
        runner_failure: dict[str, Any] = {
            "status": "failed",
            "error_code": reason,
        }
        if isinstance(exc, (RunnerExecutionError, RunnerTimeoutError)):
            evidence = getattr(exc, "evidence", None)
            if isinstance(evidence, Mapping):
                runner_failure["evidence"] = dict(evidence)
            terminal_result = getattr(exc, "result", None)
            if isinstance(terminal_result, Mapping):
                runner_failure["result"] = dict(terminal_result)
        return {
            "status": "failed",
            "reason": reason,
            "scenario": {
                "id": scenario_id,
                "revision": scenario_revision,
                "artifact_digest": pin["artifact_digest"],
            },
            "runner": runner_failure,
        }
    final_version = read_mautic_version_evidence_read_only(str(install.root))
    return {
        "status": "succeeded",
        "scenario": {"id": scenario_id, "revision": scenario_revision, "artifact_digest": pin["artifact_digest"]},
        "instance_uid": instance_uid,
        "application_root": str(install.root),
        "runner": runner_result,
        "patch": {"status": "scenario_owned" if patch is not None else "not_available", "cache": patch_cache},
        "cache_clear": {"status": "scenario_owned"},
        "final_version": final_version,
        "inventory_rescan": {"status": "scenario_owned"},
    }


def load_scenario_artifact(
    config: Any,
    pin: Mapping[str, Any],
    *,
    scenario_id: str,
    scenario_revision: str,
    idempotency_key: str,
    downloader: Callable[[Mapping[str, Any]], bytes] | None,
    instance_uid: str = "",
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Load the exact local scenario or fetch/activate the exact MCC pin."""
    store = _scenario_store(config, instance_uid)
    digest = str(pin["artifact_digest"])
    revision = str(pin["artifact_revision"])
    raw = store.read_active(revision=revision, digest=digest)
    delivery: dict[str, Any] = {
        "status": "local_cache_hit",
        "revision": revision,
        "digest": digest,
        "size_bytes": int(pin["artifact_size_bytes"]),
        "idempotent": True,
    }
    if raw is None:
        if downloader is None:
            raise MauticUpgradeScenarioError("mautic_upgrade_scenario_artifact_downloader_unavailable")
        try:
            raw = downloader(pin)
        except Exception as exc:
            raise MauticUpgradeScenarioError("mautic_upgrade_scenario_artifact_download_failed") from exc
        if not isinstance(raw, bytes):
            raise MauticUpgradeScenarioError("mautic_upgrade_scenario_artifact_download_invalid")
        activated = store.deliver(
            pin=pin,
            artifact=raw,
            verify=lambda candidate, _payload: {
                "artifact_revision": candidate["artifact_revision"],
                "artifact_digest": candidate["artifact_digest"],
            },
            binding={
                "scenario_id": scenario_id,
                "scenario_revision": scenario_revision,
                "idempotency_key": idempotency_key,
            },
        )
        delivery = dict(activated["receipt"])
        raw = Path(str(activated["artifact_path"])).read_bytes()
    if len(raw) != int(pin["artifact_size_bytes"]):
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_artifact_size_mismatch")
    if "sha256:" + hashlib.sha256(raw).hexdigest() != digest:
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_artifact_sha256_mismatch")
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_document_invalid") from exc
    if not isinstance(document, dict):
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_document_invalid")
    return document, delivery


def validate_scenario_document(
    document: Mapping[str, Any],
    *,
    pin: Mapping[str, Any],
    scenario_id: str,
    scenario_revision: str,
    instance_uid: str,
    application_root: str,
) -> dict[str, Any]:
    value = dict(document)
    required = {"schema", "contract_version", "scenario_id", "scenario_revision", "scenario_digest", "instance_uid", "application_root", "source_version", "target_version", "cli", "post"}
    if not required.issubset(value) or set(value) - required - {"context", "patch"} or value["schema"] != SCENARIO_SCHEMA or value["contract_version"] != CONTRACT_VERSION:
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_schema_invalid")
    if value["scenario_id"] != scenario_id or value["scenario_revision"] != scenario_revision:
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_binding_mismatch")
    if value["scenario_digest"] != _scenario_content_sha(value):
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_content_digest_mismatch")
    if value["instance_uid"] != instance_uid or value["application_root"] != application_root:
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_instance_binding_mismatch")
    source = _version(value["source_version"], "mautic_upgrade_scenario_source_version_invalid")
    target = _version(value["target_version"], "mautic_upgrade_scenario_target_version_invalid")
    cli = _mapping(value["cli"], "mautic_upgrade_scenario_cli_invalid")
    cli_required = {"mode", "yes", "backup", "with_system_upgrade", "allow_minor", "allow_major", "allow_release_transition", "mcc_preflighted_single_instance"}
    if set(cli) != cli_required or cli["mode"] not in {"auto", "zip", "composer"}:
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_cli_invalid")
    if any(type(cli[key]) is not bool for key in cli_required - {"mode"}) or cli["yes"] is not True or cli["mcc_preflighted_single_instance"] is not True:
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_cli_invalid")
    patch_value = value.get("patch")
    patch = None
    if patch_value is not None:
        patch = _mapping(patch_value, "mautic_upgrade_scenario_patch_invalid")
        patch_required = {"catalog_revision", "catalog_sha256", "plan_sha256", "run_id", "plan"}
        if set(patch) != patch_required:
            raise MauticUpgradeScenarioError("mautic_upgrade_scenario_patch_invalid")
        catalog_revision = _identifier(patch["catalog_revision"], "mautic_upgrade_scenario_patch_invalid")
        catalog_sha = _digest(patch["catalog_sha256"], "mautic_upgrade_scenario_patch_invalid")
        run_id = _identifier(patch["run_id"], "mautic_upgrade_scenario_patch_invalid", 128)
        plan = _mapping(patch["plan"], "mautic_upgrade_scenario_patch_invalid")
        plan_sha = _digest(patch["plan_sha256"], "mautic_upgrade_scenario_patch_invalid")
        if plan_sha != _canonical_sha(plan) or plan.get("run_id") != run_id:
            raise MauticUpgradeScenarioError("mautic_upgrade_scenario_patch_binding_mismatch")
        if plan.get("source_version") != source or plan.get("target_version") != target:
            raise MauticUpgradeScenarioError("mautic_upgrade_scenario_patch_version_mismatch")
        try:
            from mcd_agent.install_type import detect_install_type
            from mcd_agent.mautic_patch_plan import validate_upgrade_plan
            validate_upgrade_plan(
                json.dumps(plan, ensure_ascii=True, sort_keys=True, separators=(",", ":")),
                source,
                target,
                (detect_install_type(application_root) if cli["mode"] == "auto" else str(cli["mode"])),
            )
        except Exception as exc:
            raise MauticUpgradeScenarioError("mautic_upgrade_scenario_patch_plan_invalid") from exc
    post = _mapping(value["post"], "mautic_upgrade_scenario_post_invalid")
    if set(post) != {"cache_clear", "inventory_rescan"} or post["cache_clear"] is not True or post["inventory_rescan"] is not True:
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_post_invalid")
    return {
        **value,
        "source_version": source,
        "target_version": target,
        "cli": cli,
        **({"patch": {
            **patch,
            "catalog_revision": catalog_revision,
            "catalog_sha256": catalog_sha,
            "plan_sha256": plan_sha,
            "run_id": run_id,
            "plan": plan,
        }} if patch is not None else {}),
    }


def _safe_projection(
    value: Mapping[str, Any],
    *,
    root: str,
    instance_uid: str,
    artifact_digest: str,
) -> dict[str, Any]:
    cli = dict(value["cli"])
    projection = {
        "scenario_id": value["scenario_id"],
        "scenario_revision": value["scenario_revision"],
        "scenario_digest": value["scenario_digest"],
        "artifact_digest": artifact_digest,
        "root": root,
        "instance_uid": instance_uid,
        "source_version": value["source_version"],
        "target_version": value["target_version"],
        **cli,
    }
    patch = value.get("patch")
    if isinstance(patch, Mapping):
        projection.update({
            "patch_catalog_revision": patch["catalog_revision"],
            "patch_catalog_sha256": patch["catalog_sha256"],
            "patch_plan_sha256": patch["plan_sha256"],
            "patch_run_id": patch["run_id"],
        })
    else:
        projection["patch_source"] = "mcd-resolved-before-apply"
    return projection


def _write_json_context(directory: Path, name: str, value: Mapping[str, Any]) -> str:
    path = directory / name
    raw = canonical_json(dict(value)) + b"\n"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise
    return str(path)


def _resolve_patch_plan(config: Any, install: Any, *, source: str, target: str, mode: str) -> Mapping[str, Any] | None:
    """Ask the existing MCD patch resolver for the optional current plan."""
    if not str(getattr(config, "mcc_url", "") or "").strip():
        return None
    try:
        from mcd_agent.mautic_patch_resolution import resolve_plan
        from mcd_agent.install_type import detect_install_type
        selected_mode = detect_install_type(install.root) if mode == "auto" else mode
        selected = resolve_plan(
            config,
            install,
            trigger="upgrade_lifecycle",
            phase="dependency_update_preflight",
            operation="apply",
            observed_version=source,
            observed_major=int(source.split(".", 1)[0]),
            target_version=target,
            install_type=selected_mode,
        )
        return selected if selected.get("status") == "selected" else None
    except Exception:
        # A missing MCC connection means the verified local scenario remains
        # authoritative; the upgrade itself still follows that scenario.
        return None


def _stage_patch_plan(config: Any, instance_uid: str, selected: Mapping[str, Any]) -> dict[str, Any]:
    """Materialise and re-check all selected patch bytes before apply."""
    plan = _mapping(selected.get("plan"), "mautic_upgrade_scenario_patch_plan_invalid")
    run_id = _identifier(plan.get("run_id"), "mautic_upgrade_scenario_patch_plan_invalid", 128)
    state_path = Path(str(getattr(config, "state_db_path", "") or "")).expanduser().resolve()
    root = state_path.parent / "patches" / _identifier(instance_uid, "mautic_upgrade_scenario_instance_invalid") / run_id
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    from mcd_agent.mautic_patch_resolution import canonical_json_sha256
    plan_sha256 = canonical_json_sha256(plan)
    expected_plan_sha256 = str(selected.get("plan_sha256") or "").lower().removeprefix("sha256:")
    if expected_plan_sha256 and (
        not re.fullmatch(r"[0-9a-f]{64}", expected_plan_sha256)
        or expected_plan_sha256 != plan_sha256
    ):
        raise MauticUpgradeScenarioError("mautic_upgrade_scenario_patch_plan_sha256_mismatch")
    plan_file = root / "plan.json"
    plan_temporary = root / ".plan.json.tmp"
    with plan_temporary.open("wb") as handle:
        os.chmod(plan_temporary, 0o600)
        handle.write(canonical_json(plan) + b"\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(plan_temporary, plan_file)
    files: list[dict[str, Any]] = []
    for payload in plan.get("payloads", []) if isinstance(plan.get("payloads"), list) else []:
        item = _mapping(payload, "mautic_upgrade_scenario_patch_payload_invalid")
        relative = _text(item.get("path"), "mautic_upgrade_scenario_patch_payload_invalid", 512)
        if relative.startswith("/") or ".." in Path(relative).parts:
            raise MauticUpgradeScenarioError("mautic_upgrade_scenario_patch_payload_path_invalid")
        encoded = item.get("content_base64")
        expected = str(item.get("sha256") or "").lower()
        if not isinstance(encoded, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
            raise MauticUpgradeScenarioError("mautic_upgrade_scenario_patch_payload_invalid")
        try:
            content = base64.b64decode(encoded, validate=True)
        except (ValueError, TypeError) as exc:
            raise MauticUpgradeScenarioError("mautic_upgrade_scenario_patch_payload_invalid") from exc
        if hashlib.sha256(content).hexdigest() != expected:
            raise MauticUpgradeScenarioError("mautic_upgrade_scenario_patch_payload_sha256_mismatch")
        destination = (root / relative).resolve()
        if root not in destination.parents:
            raise MauticUpgradeScenarioError("mautic_upgrade_scenario_patch_payload_path_invalid")
        destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = destination.with_name("." + destination.name + ".tmp")
        with temporary.open("wb") as handle:
            os.chmod(temporary, 0o600)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
        files.append({"path": str(destination), "sha256": expected, "size_bytes": len(content)})
    return {
        "status": "staged",
        "root": str(root),
        "run_id": run_id,
        "plan_file": str(plan_file),
        "plan_sha256": plan_sha256,
        "files": files,
    }


def execute(
    job: Mapping[str, Any],
    *,
    config: Any,
    scenario_downloader: Callable[[Mapping[str, Any]], bytes] | None,
    scenario_resolver: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None,
    inventory_rescan: Callable[[], Any] | None,
) -> Mapping[str, Any]:
    value = _mapping(job.get("input"), "mautic_upgrade_scenario_input_invalid")
    required = {"instance_uid"}
    if set(value) not in (required, required | {"target"}):
        return {"status": "failed", "reason": "mautic_upgrade_scenario_input_invalid"}
    if "target" in value and (
        not isinstance(value["target"], str)
        or not value["target"].strip()
        or len(value["target"].strip()) > 64
    ):
        return {"status": "failed", "reason": "mautic_upgrade_scenario_target_invalid"}
    instance_uid = _identifier(value["instance_uid"], "mautic_upgrade_scenario_input_invalid")
    try:
        install = _install_for_uid(config, instance_uid)
        application_root = str(install.root)
        scenario_id, scenario_revision, pin, _source_version = _resolve_scenario(
            config,
            instance_uid=instance_uid,
            application_root=application_root,
            resolver=scenario_resolver,
            allow_local=bool(job.get("_local_scenario")),
        )
        if str(pin.get("artifact_media_type") or "") in {"application/x-sh", "application/x-elf"}:
            return _run_external_scenario(
                config=config,
                install=install,
                instance_uid=instance_uid,
                scenario_id=scenario_id,
                scenario_revision=scenario_revision,
                pin=pin,
                source_version=_source_version,
                job=job,
                inventory_rescan=inventory_rescan,
            )
        document, delivery = load_scenario_artifact(
            config,
            pin,
            scenario_id=scenario_id,
            scenario_revision=scenario_revision,
            idempotency_key=str(job.get("job_id") or job.get("command_id") or "scenario"),
            downloader=scenario_downloader,
            instance_uid=instance_uid,
        )
        scenario = validate_scenario_document(
            document,
            pin=pin,
            scenario_id=scenario_id,
            scenario_revision=scenario_revision,
            instance_uid=instance_uid,
            application_root=application_root,
        )
        selected_patch = scenario.get("patch")
        patch_cache: dict[str, Any] | None = None
        fresh_patch = _resolve_patch_plan(
            config,
            install,
            source=str(scenario["source_version"]),
            target=str(scenario["target_version"]),
            mode=str(scenario["cli"]["mode"]),
        )
        if fresh_patch is not None:
            selected_patch = {
                "catalog_revision": fresh_patch.get("catalog_revision"),
                "catalog_sha256": "sha256:" + str(fresh_patch.get("catalog_sha256") or ""),
                "plan_sha256": "sha256:" + str(fresh_patch.get("plan_sha256") or ""),
                "run_id": str((_mapping(fresh_patch.get("plan"), "mautic_upgrade_scenario_patch_plan_invalid")).get("run_id") or ""),
                "plan": _mapping(fresh_patch.get("plan"), "mautic_upgrade_scenario_patch_plan_invalid"),
            }
        if isinstance(selected_patch, Mapping):
            patch_cache = _stage_patch_plan(config, instance_uid, {
                "plan": selected_patch["plan"],
            })
        if isinstance(selected_patch, Mapping):
            scenario = {**scenario, "patch": dict(selected_patch)}
        from mcd_agent.install_type import detect_install_type
        effective_mode = detect_install_type(application_root) if scenario["cli"]["mode"] == "auto" else scenario["cli"]["mode"]
        projection = _safe_projection(
            scenario,
            root=application_root,
            instance_uid=instance_uid,
            artifact_digest=pin["artifact_digest"],
        )
        projection["effective_mode"] = effective_mode
        print("MCD_MAUTIC_UPGRADE_SCENARIO_PARAMETERS=" + json.dumps(projection, ensure_ascii=True, sort_keys=True, separators=(",", ":")), flush=True)
        cli = scenario["cli"]
        patch = scenario.get("patch")
        plan_json = json.dumps(patch["plan"], ensure_ascii=True, sort_keys=True, separators=(",", ":")) if isinstance(patch, Mapping) else None
        upgrade_kwargs: dict[str, Any] = {
            "config": config,
            "root": application_root,
            "mode": effective_mode,
            "yes": True,
            "do_backup": cli["backup"],
            "with_system_upgrade": cli["with_system_upgrade"],
            "target_override": scenario["target_version"],
            "allow_minor": cli["allow_minor"],
            "allow_major": cli["allow_major"],
            "allow_release_transition": cli["allow_release_transition"],
            "mcc_preflighted_single_instance": True,
            "patch_plan_json": plan_json,
            "patch_run_id": patch["run_id"] if isinstance(patch, Mapping) else None,
            "operation_id": str(job.get("job_id") or job.get("command_id") or "mautic-upgrade-scenario"),
        }
        optional = scenario.get("context")
        context = _mapping(optional, "mautic_upgrade_scenario_context_invalid") if optional is not None else {}
        allowed_context = {"repair_plan_json", "prepared_target_json", "repair_auth_context", "patch_backup_context", "mcc_release_authorization_context"}
        if set(context) - allowed_context:
            raise MauticUpgradeScenarioError("mautic_upgrade_scenario_context_invalid")
        upgrade_kwargs["repair_plan_json"] = context.get("repair_plan_json") or None
        upgrade_kwargs["prepared_target_json"] = context.get("prepared_target_json") or None
        if context.get("repair_auth_context") is not None or context.get("patch_backup_context") is not None or context.get("mcc_release_authorization_context") is not None:
            base = Path(str(getattr(config, "state_db_path"))).resolve().parent
            with tempfile.TemporaryDirectory(prefix="mcd-upgrade-scenario-", dir=base) as temporary:
                directory = Path(temporary)
                if context.get("repair_auth_context") is not None:
                    upgrade_kwargs["repair_auth_context_file"] = _write_json_context(directory, "repair-auth.json", _mapping(context["repair_auth_context"], "mautic_upgrade_scenario_context_invalid"))
                if context.get("patch_backup_context") is not None:
                    upgrade_kwargs["patch_backup_context_file"] = _write_json_context(directory, "patch-backup.json", _mapping(context["patch_backup_context"], "mautic_upgrade_scenario_context_invalid"))
                if context.get("mcc_release_authorization_context") is not None:
                    release_path = _write_json_context(directory, "release-auth.json", _mapping(context["mcc_release_authorization_context"], "mautic_upgrade_scenario_context_invalid"))
                    upgrade_kwargs["mcc_release_authorization_context_file"] = release_path
                    upgrade_kwargs["mcc_release_authorization_context_sha256"] = hashlib.sha256(Path(release_path).read_bytes()).hexdigest()
                from mcd_agent.mautic_upgrade import run_upgrade_apply
                rc = run_upgrade_apply(**upgrade_kwargs)
        else:
            from mcd_agent.mautic_upgrade import run_upgrade_apply
            rc = run_upgrade_apply(**upgrade_kwargs)
        if rc != 0:
            return {"status": "failed", "reason": "mautic_upgrade_scenario_failed", "scenario": {"id": scenario_id, "revision": scenario_revision, "digest": pin["artifact_digest"]}, "cli_parameters": projection}
        from mcd_agent.mautic_version_cache import read_mautic_version_evidence_read_only
        final_version = read_mautic_version_evidence_read_only(application_root)
        inventory = inventory_rescan() if inventory_rescan is not None else {"status": "not_configured"}
        return {
            "status": "succeeded",
            "scenario": {
                "id": scenario_id,
                "revision": scenario_revision,
                "digest": scenario["scenario_digest"],
                "artifact_digest": pin["artifact_digest"],
                "delivery": delivery,
            },
            "instance_uid": instance_uid,
            "application_root": application_root,
            "cli_parameters": projection,
            "patch": {
                "status": "staged" if isinstance(patch, Mapping) else "not_available",
                **({
                    "catalog_revision": patch["catalog_revision"],
                    "catalog_sha256": patch["catalog_sha256"],
                    "plan_sha256": patch["plan_sha256"],
                    "run_id": patch["run_id"],
                } if isinstance(patch, Mapping) else {}),
                "cache": patch_cache,
                "selected": [
                    {"id": row.get("id"), "payload_path": row.get("payload_path"), "payload_sha256": next((item.get("sha256") for item in patch["plan"].get("payloads", []) if item.get("path") == row.get("payload_path")), None)}
                    for row in (patch["plan"].get("patches", []) if isinstance(patch, Mapping) else []) if isinstance(row, Mapping)
                ],
            },
            "cache_clear": {"status": "succeeded", "owner": "mcd-cli-mautic-upgrade"},
            "final_version": final_version,
            "inventory_rescan": inventory,
        }
    except MauticUpgradeScenarioError as exc:
        return {"status": "failed", "reason": str(exc)}
    except Exception as exc:
        return {"status": "failed", **_bounded_exception_diagnostic(exc, failed_stage="scenario_execution")}


def execute_local_file(
    config: Any,
    *,
    scenario_file: str,
    expected_sha256: str,
    root: str | None = None,
    inventory_rescan: Callable[[], Any] | None = None,
) -> Mapping[str, Any]:
    """Run one locally staged scenario through the same MCD execution path."""
    path = Path(str(scenario_file or ""))
    if not path.is_absolute() or not path.is_file() or path.is_symlink():
        return {"status": "failed", "reason": "mautic_upgrade_scenario_file_invalid"}
    expected = str(expected_sha256 or "").strip().lower()
    if re.fullmatch(r"[0-9a-f]{64}", expected):
        expected = "sha256:" + expected
    if not _SHA_RE.fullmatch(expected):
        return {"status": "failed", "reason": "mautic_upgrade_scenario_sha256_invalid"}
    try:
        raw = path.read_bytes()
        if "sha256:" + hashlib.sha256(raw).hexdigest() != expected:
            return {"status": "failed", "reason": "mautic_upgrade_scenario_sha256_mismatch"}
        document = json.loads(raw.decode("utf-8"))
        if not isinstance(document, Mapping):
            raise MauticUpgradeScenarioError("mautic_upgrade_scenario_document_invalid")
        scenario_id = _identifier(document.get("scenario_id"), "mautic_upgrade_scenario_document_invalid")
        scenario_revision = _identifier(document.get("scenario_revision"), "mautic_upgrade_scenario_document_invalid")
        instance_uid = _identifier(document.get("instance_uid"), "mautic_upgrade_scenario_document_invalid")
        application_root = _text(document.get("application_root"), "mautic_upgrade_scenario_document_invalid", 4096)
        if root and str(root) != application_root:
            return {"status": "failed", "reason": "mautic_upgrade_scenario_root_mismatch"}
        pin = {
            "artifact_path": str(path),
            "artifact_grant": "local",
            "artifact_digest": expected,
            "artifact_size_bytes": len(raw),
            "artifact_media_type": "application/json",
            "artifact_revision": scenario_revision,
            "artifact_trust_mode": "local_file",
            "artifact_transport": "local_file",
            "trusted_catalog": {
                "source": "local",
                "transport": "local_file",
                "status": "active",
                "revision": scenario_revision,
                "artifact_digest": expected,
            },
        }
        return execute(
            {
                "job_id": "cli-mautic-upgrade-scenario-" + scenario_revision,
                "command_id": "apply",
                "_local_scenario": True,
                "input": {
                    "instance_uid": instance_uid,
                },
            },
            config=config,
            scenario_downloader=lambda _pin: raw,
            scenario_resolver=lambda _request: {
                "status": "matched",
                "scenario_id": scenario_id,
                "scenario_revision": scenario_revision,
                "scenario_artifact": pin,
            },
            inventory_rescan=inventory_rescan,
        )
    except MauticUpgradeScenarioError as exc:
        return {"status": "failed", "reason": str(exc)}
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {"status": "failed", "reason": "mautic_upgrade_scenario_file_invalid"}

