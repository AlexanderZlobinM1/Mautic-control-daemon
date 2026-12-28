"""Describe actual local handlers; execution keeps its existing CLI routes."""
from __future__ import annotations

import copy
import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping

from mcd_agent import __version__

SCHEMA = "mcd-operation-support-v1"
_IDENTITY = re.compile(r"[a-z][a-z0-9_.:-]{0,127}")
_TOKEN = re.compile(r"[a-z][a-z0-9:_-]{0,63}")
_FLAG = re.compile(r"--[a-z][a-z0-9-]{0,63}")
_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
_DIGEST = re.compile(r"(?:sha256:)?([0-9a-f]{64})")
_TYPES = {"string", "path", "semver", "reference", "url", "boolean"}


@dataclass(frozen=True)
class NativeOperation:
    operation_id: str
    handler: Callable[..., Any]
    command: Mapping[str, Any]
    scope: str = "host"
    runtime_operation: str | None = None
    instance_bindings: Mapping[str, str] | None = None
    instance_profiles: tuple[str, ...] = ("active", "backup", "quarantine", "cluster")
    include_retired: bool = False
    supports_instance: Callable[[Mapping[str, Any]], bool] | None = None


def local_runtime_context(config_path: str) -> Any:
    """Inspect installed artifacts without config migration or remote recovery."""
    from pathlib import Path
    from types import SimpleNamespace
    import sys
    from mcd_agent.config import _load_toml_with_includes
    data = _load_toml_with_includes(config_path) if Path(config_path).is_file() else {}
    return SimpleNamespace(config_file_path=config_path,
                           mcd_install_dir=str(Path(sys.prefix).parent),
                           state_db_path=data.get("runtime", {}).get("state_db_path", "/opt/mcd/var/mcd-state.db"),
                           php_bin=data.get("runtime", {}).get("php_bin", "/usr/bin/php"),
                           mautic_run_as_user=data.get("runtime", {}).get("mautic_run_as_user") or "www-data",
                           scenario_update_holds=data.get("runtime", {}).get("scenario_update_holds", []))


def _digest(value: Any) -> str:
    match = _DIGEST.fullmatch(str(value or ""))
    if match is None:
        raise ValueError("operation_support_digest_invalid")
    return "sha256:" + match.group(1)


def _command(value: Mapping[str, Any]) -> dict[str, Any]:
    if set(value) != {"tokens", "inputs", "fixed_arguments", "metadata_arguments"}:
        raise ValueError("operation_support_command_invalid")
    tokens = value["tokens"]
    if not isinstance(tokens, list) or not 1 <= len(tokens) <= 8 or any(not isinstance(x, str) or not _TOKEN.fullmatch(x) for x in tokens):
        raise ValueError("operation_support_command_invalid")
    inputs = value["inputs"]
    if not isinstance(inputs, Mapping) or set(inputs) != {"required", "optional"}:
        raise ValueError("operation_support_inputs_invalid")
    names, flags = set(), {"--config", "--scenario-catalog-sha256"}
    for group in ("required", "optional"):
        rows = inputs[group]
        if not isinstance(rows, list) or len(rows) > 64:
            raise ValueError("operation_support_inputs_invalid")
        for row in rows:
            if not isinstance(row, Mapping) or set(row) != {"name", "flag", "type"}:
                raise ValueError("operation_support_inputs_invalid")
            name, flag = row["name"], row["flag"]
            if (not isinstance(name, str) or not _NAME.fullmatch(name) or name in names
                    or not isinstance(flag, str) or not _FLAG.fullmatch(flag) or flag in flags
                    or row["type"] not in _TYPES):
                raise ValueError("operation_support_inputs_invalid")
            names.add(name)
            flags.add(flag)
    fixed = value["fixed_arguments"]
    if not isinstance(fixed, list) or len(fixed) > 64 or any(not isinstance(x, str) or not 1 <= len(x) <= 2048 or "\0" in x for x in fixed):
        raise ValueError("operation_support_command_invalid")
    if any(x in flags for x in fixed if x.startswith("--")):
        raise ValueError("operation_support_inputs_invalid")
    metadata = value["metadata_arguments"]
    if not isinstance(metadata, list) or len(metadata) > 1:
        raise ValueError("operation_support_command_invalid")
    for row in metadata:
        if not isinstance(row, Mapping) or set(row) != {"flag", "value"} or row["flag"] != "--scenario-catalog-sha256":
            raise ValueError("operation_support_command_invalid")
        _digest(row["value"])
    return copy.deepcopy(dict(value))


def _native_row(declaration: NativeOperation, instance: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
    if not isinstance(declaration, NativeOperation) or not callable(declaration.handler):
        raise ValueError("operation_support_native_handler_unavailable")
    if not _IDENTITY.fullmatch(declaration.operation_id):
        raise ValueError("operation_support_identity_invalid")
    command = _command(declaration.command)
    if declaration.scope not in {"host", "instance"}:
        raise ValueError("operation_support_scope_invalid")
    if (instance is None) != (declaration.scope == "host"):
        return None
    if instance is not None:
        if instance.get('_retired_context') and not declaration.include_retired:
            return None
        retired_missing = declaration.include_retired and instance.get('_retired_context') and not instance.get('_root_present')
        if (not retired_missing and instance.get('_instance_profile') not in declaration.instance_profiles) or instance.get('_pending_target'):
            return None
    if declaration.runtime_operation:
        from mcd_agent.runtime_matrix import build_runtime_profile
        profile = build_runtime_profile(runtime=instance["runtime"], install_type=instance["install_type"],
                                        capabilities=instance["runtime_capabilities"])
        if not profile.allows(declaration.runtime_operation):
            return None
    if declaration.supports_instance is not None and (instance is None or not declaration.supports_instance(instance)):
        return None
    for name, field in (declaration.instance_bindings or {}).items():
        matches = [item for group in command["inputs"].values() for item in group if item["name"] == name]
        value = instance.get(field) if instance is not None else None
        if len(matches) != 1:
            raise ValueError('operation_support_instance_binding_invalid')
        if not isinstance(value, str) or not value:
            if matches[0] in command['inputs']['optional']:
                command['inputs']['optional'].remove(matches[0])
                continue
            raise ValueError("operation_support_instance_binding_invalid")
        command["fixed_arguments"].extend([matches[0]["flag"], value])
        for group in command["inputs"]:
            command["inputs"][group] = [item for item in command["inputs"][group] if item["name"] != name]
    if command["metadata_arguments"]:
        raise ValueError("operation_support_command_invalid")
    command = _command(command)
    return {"operation_id": declaration.operation_id, "provider": "native", "command": command,
            "context": {"input_defaults": {}, "receipt": {}},
            "binding": {"handler": declaration.handler.__module__ + ":" + declaration.handler.__qualname__}}


def _version(value: str) -> tuple[int, int, int] | None:
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", value)
    return tuple(map(int, match.groups())) if match else None


def _local_context(record: Mapping[str, Any]) -> dict[str, Any]:
    from pathlib import Path
    from mcd_agent.scenario_rules import _typed
    rules = record["rules"]
    catalog_path = Path(record["catalog_path"])
    raw = catalog_path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != _digest(record["catalog_sha256"])[7:]:
        raise ValueError("operation_support_context_integrity")
    manifest = json.loads(raw)
    reference = (manifest.get("publication") or {}).get("input_defaults")
    defaults = {}
    if reference is not None:
        path = reference["path"]
        if not isinstance(path, str) or Path(path).is_absolute() or ".." in Path(path).parts:
            raise ValueError("operation_support_context_invalid")
        members = [item for item in manifest["files"] if item["path"] == path]
        if len(members) != 1 or any(members[0][key] != reference[key] for key in ("sha256", "size")):
            raise ValueError("operation_support_context_invalid")
        file = catalog_path.parent / path
        data = file.read_bytes()
        if file.is_symlink() or len(data) != reference["size"] or hashlib.sha256(data).hexdigest() != _digest(reference["sha256"])[7:]:
            raise ValueError("operation_support_context_integrity")
        policy = json.loads(data)
        if set(policy) != {"schema", "values"} or policy["schema"] != "mcc-scenario-input-defaults-v1" or not isinstance(policy["values"], dict):
            raise ValueError("operation_support_context_invalid")
        declarations = {item["name"]: item for group in ("required", "optional") for item in rules["command"]["inputs"][group]}
        # Instance/job identity remains caller/observed context, never a package default.
        reserved = {"instance_uid", "instance_code", "root", "application_root", "domain", "primary_domain",
                    "database_name", "database_user", "run_id", "host_address", "host_name",
                    "image_ref", "image_digest", "image_catalog", "image_catalog_sha256", "image_catalog_size",
                    "runtime_image_ref", "runtime_image_digest"}
        for name, value in policy["values"].items():
            if name not in declarations or name in reserved or re.search(r"(?:password|secret|token|private_key)", name, re.I):
                raise ValueError("operation_support_context_invalid")
            declared_type = declarations[name]["type"]
            # Published scenario defaults may point at an alternatives-managed
            # executable (for example /usr/bin/mysql -> /usr/bin/mariadb).
            # Normalize only executable path inputs before the final typed
            # binding.  Directory/socket paths retain the strict no-symlink
            # contract, and missing/non-executable targets fail closed.
            if declared_type == "path" and name.endswith("_bin"):
                from mcd_agent.scenario_context import _normalize_runtime_executable
                value = _normalize_runtime_executable(value)
            defaults[name] = _typed(value, declared_type)
    receipt = rules.get("receipt") or {}
    if len(json.dumps(receipt)) > 16384:
        raise ValueError("operation_support_context_invalid")
    return {"input_defaults": defaults, "receipt": copy.deepcopy(receipt)}


def _scenario_row(record: Mapping[str, Any], instance: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
    # The provider is the same verified local loader used by CLI construction.
    # No current remote catalog, network fetch, or version-derived fallback.
    rules = record["rules"]
    minimum = (rules.get("applicability") or {}).get("minimum_agent_version")
    if minimum and (_version(__version__) is None or _version(str(minimum)) is None or _version(__version__) < _version(str(minimum))):
        return None
    if instance is not None:
        if instance.get('_retired_context') and not rules.get('context',{}).get('inventory',{}).get('include_retired'):
            return None
        from mcd_agent.scenario_command_runtime import _check_applicability
        from mcd_agent.scenario_rules import ScenarioRulesError
        try:
            _check_applicability(rules, instance)
        except ScenarioRulesError:
            return None
        for name in rules.get("context", {}).get("required", []):
            expression = rules["context"]["bindings"].get(name, "")
            if expression.startswith("selected_instance.") and "|" not in expression:
                value = instance.get(expression.removeprefix("selected_instance."))
                if value is None or value == "":
                    return None
    operation_id = str(rules["module"]["id"]) + ":" + str(rules["module"]["capability"])
    if not isinstance(operation_id, str) or not _IDENTITY.fullmatch(operation_id):
        raise ValueError("operation_support_identity_invalid")
    catalog = _digest(record["catalog_sha256"])
    command = _command({"tokens": list(rules["command"]["tokens"]),
                        "inputs": {key: rules["command"]["inputs"][key] for key in ("required", "optional")}, "fixed_arguments": [],
                        "metadata_arguments": [{"flag": "--scenario-catalog-sha256", "value": catalog}]})
    return {"operation_id": operation_id, "provider": "scenario", "command": command,
            "context": _local_context(record),
            "binding": {"scenario_id": record["scenario_id"], "scenario_revision": record["scenario_revision"],
                        "catalog_sha256": catalog, "rules_sha256": _digest(record["rules_sha256"]),
                        "bundle_manifest_sha256": _digest(record["bundle_manifest_sha256"]),
                        "executable_sha256": _digest(rules["argv_translation"]["executable"]["sha256"])}}


def collect_operation_support(config: Any, *, operation: str | None = None,
                              instance_uid: str | None = None, expected_root: str | None = None,
                              expected_domain: str | None = None,
                              native: Iterable[NativeOperation] | None = None,
                              scenarios: Iterable[Mapping[str, Any]] | None = None) -> dict[str, Any]:
    errors: set[str] = set()
    instance = None
    public = None
    scope = "instance" if instance_uid is not None else "host"
    try:
        from mcd_agent.operation_support_providers import native_operations, scenario_operations
        native = tuple(native_operations() if native is None else native)
        scenarios = tuple(scenario_operations(config) if scenarios is None else scenarios)
        if instance_uid is not None:
            from mcd_agent.operation_support_context import selected_instance, public_instance
            try:
                instance = selected_instance(config, instance_uid, expected_root=expected_root, expected_domain=expected_domain)
            except ValueError as exc:
                permits_retired = (any(item.include_retired and (operation is None or item.operation_id == operation) for item in native)
                    or any(item['rules'].get('context',{}).get('inventory',{}).get('include_retired')
                           and (operation is None or item['rules']['module']['id']+':'+item['rules']['module']['capability'] == operation) for item in scenarios))
                if str(exc) != 'operation_support_instance_not_current' or not permits_retired or expected_root is None or expected_domain is None:
                    raise
                instance = selected_instance(config, instance_uid, expected_root=expected_root, expected_domain=expected_domain,include_retired=True)
            public = public_instance(instance)
        elif expected_root is not None or expected_domain is not None:
            raise ValueError("operation_support_instance_required")
        rows: list[dict[str, Any]] = []
        for declaration in native:
            try:
                row = _native_row(declaration, instance)
                if row is not None:
                    rows.append(row)
            except (ValueError, TypeError, AttributeError):
                errors.add("operation_support_native_handler_invalid")
        for record in scenarios:
            try:
                row = _scenario_row(record, instance)
                if row is not None:
                    rows.append(row)
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                errors.add("operation_support_scenario_handler_invalid")
        grouped: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            grouped.setdefault(row["operation_id"], []).append(row)
        rows = [group[0] for group in grouped.values() if len(group) == 1]
        if any(len(group) != 1 for group in grouped.values()):
            errors.add("operation_support_ambiguous")
        if len(rows) > 512:
            raise ValueError("operation_support_limit_exceeded")
        if operation is not None:
            rows = [row for row in rows if row["operation_id"] == operation]
            if not rows:
                errors.add("operation_not_supported")
        return {"schema": SCHEMA, "contract_version": "1.0", "status": "ok", "complete": True,
                "scope": scope, "instance": public,
                "operations": sorted(rows, key=lambda row: row["operation_id"]), "errors": sorted(errors)}
    except Exception as error:
        code = str(error)
        if not re.fullmatch(r"operation_support_instance_[a-z_]+", code):
            code = "operation_support_registry_unavailable"
        return {"schema": SCHEMA, "contract_version": "1.0", "status": "failed", "complete": True,
                "scope": scope, "instance": public, "operations": [], "errors": [code]}
