"""Generic, catalog-driven command rules for external scenario executables.

The scenario owns its work.  MCD only verifies the published rules sidecar,
binds observed context to typed argv fields, and launches the verified
entrypoint through the existing supervisor.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Mapping


RULES_SCHEMA = "mcd-command-rules-v1"
RULES_CONTRACT_VERSION = "1.0"
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_SEMVER_RE = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
_PROVIDER_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}(?:\.[a-z][a-z0-9_]{0,63}){0,2}$")
_ALLOWED_TYPES = {"string", "semver", "path", "reference", "url"}
_ALLOWED_AUTHORITIES = {"mcd_context", "published_closure"}
_FIELD_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


class ScenarioRulesError(ValueError):
    """Bounded, secret-free rules validation/translation failure."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = str(code)


def _mapping(value: Any, code: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ScenarioRulesError(code)
    return dict(value)


def _text(value: Any, code: str, maximum: int = 512) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum or "\x00" in value:
        raise ScenarioRulesError(code)
    return value.strip()


def _sha(value: Any, code: str) -> str:
    raw = _text(value, code, 71).lower()
    if raw.startswith("sha256:"):
        raw = raw[7:]
    if not _SHA_RE.fullmatch(raw):
        raise ScenarioRulesError(code)
    return raw


def _safe_relative(value: Any, code: str) -> str:
    path = Path(_text(value, code, 512))
    if path.is_absolute() or not path.parts or ".." in path.parts:
        raise ScenarioRulesError(code)
    return path.as_posix()


def _arg(value: Any, code: str) -> dict[str, Any]:
    item = _mapping(value, code)
    if set(item) - {"name", "flag", "type"} or not {"name", "flag", "type"}.issubset(item):
        raise ScenarioRulesError(code)
    name = _text(item["name"], code, 64)
    flag = _text(item["flag"], code, 128)
    if not _FIELD_RE.fullmatch(name) or flag in {"--config", "--scenario-catalog-sha256"} or not re.fullmatch(r"--[a-z][a-z0-9-]{0,63}", flag) or item["type"] not in _ALLOWED_TYPES:
        raise ScenarioRulesError(code)
    return {"name": name, "flag": flag, "type": item["type"]}


def validate_rules(value: Mapping[str, Any]) -> dict[str, Any]:
    root = _mapping(value, "scenario_rules_document_invalid")
    if root.get("schema") != RULES_SCHEMA or root.get("contract_version") != RULES_CONTRACT_VERSION:
        raise ScenarioRulesError("scenario_rules_schema_invalid")
    module = _mapping(root.get("module"), "scenario_rules_module_invalid")
    module_id = _text(module.get("id"), "scenario_rules_module_invalid", 128)
    capability = _text(module.get("capability"), "scenario_rules_module_invalid", 128)
    if module.get("identity_source") != "rules":
        raise ScenarioRulesError("scenario_rules_module_invalid")
    command = _mapping(root.get("command"), "scenario_rules_command_invalid")
    tokens = command.get("tokens")
    if not isinstance(tokens, list) or not 1 <= len(tokens) <= 8 or any(
        not isinstance(item, str) or not re.fullmatch(r"[a-z][a-z0-9:_-]{0,63}", item) for item in tokens
    ):
        raise ScenarioRulesError("scenario_rules_command_invalid")
    if command.get("argument_policy") != "reject_unknown":
        raise ScenarioRulesError("scenario_rules_argument_policy_invalid")
    inputs = _mapping(command.get("inputs"), "scenario_rules_inputs_invalid")
    required = [_arg(item, "scenario_rules_input_invalid") for item in inputs.get("required", [])]
    optional = [_arg(item, "scenario_rules_input_invalid") for item in inputs.get("optional", [])]
    names = [item["name"] for item in required + optional]
    flags = [item["flag"] for item in required + optional]
    if len(set(names)) != len(names) or len(set(flags)) != len(flags):
        raise ScenarioRulesError("scenario_rules_input_duplicate")
    forbidden = inputs.get("forbidden_caller_arguments")
    if not isinstance(forbidden, list) or any(not isinstance(item, str) or not item.startswith("--") for item in forbidden):
        raise ScenarioRulesError("scenario_rules_forbidden_arguments_invalid")
    context = _mapping(root.get("context"), "scenario_rules_context_invalid")
    providers = context.get("providers")
    if not isinstance(providers, list) or not providers:
        raise ScenarioRulesError("scenario_rules_providers_invalid")
    for provider in providers:
        item = _mapping(provider, "scenario_rules_provider_invalid")
        _text(item.get("id"), "scenario_rules_provider_invalid", 64)
        fields = item.get("fields")
        if not isinstance(fields, list) or any(not isinstance(field, str) or not _FIELD_RE.fullmatch(field) for field in fields):
            raise ScenarioRulesError("scenario_rules_provider_invalid")
    inventory_scope = context.get("inventory")
    if inventory_scope is not None:
        inventory_scope = _mapping(inventory_scope, "scenario_rules_inventory_scope_invalid")
        if set(inventory_scope) != {"include_retired", "expected_root", "expected_domain"} or inventory_scope["include_retired"] is not True:
            raise ScenarioRulesError("scenario_rules_inventory_scope_invalid")
        for field, kind in (("expected_root", "path"), ("expected_domain", "string")):
            expression = inventory_scope[field]
            item = next((item for item in required if expression == "command.inputs." + item["name"]), None)
            if item is None or item["type"] != kind:
                raise ScenarioRulesError("scenario_rules_inventory_scope_invalid")
    bindings = _mapping(context.get("bindings"), "scenario_rules_bindings_invalid")
    for name, source in bindings.items():
        if not _FIELD_RE.fullmatch(name) or not isinstance(source, str) or any(not _PROVIDER_RE.fullmatch(part) for part in source.split("|")):
            raise ScenarioRulesError("scenario_rules_binding_invalid")
    translation = _mapping(root.get("argv_translation"), "scenario_rules_argv_invalid")
    executable = _mapping(translation.get("executable"), "scenario_rules_executable_invalid")
    _safe_relative(executable.get("path"), "scenario_rules_executable_invalid")
    _sha(executable.get("sha256"), "scenario_rules_executable_invalid")
    if type(executable.get("size")) is not int or executable["size"] < 1 or executable["executable"] is not True:
        raise ScenarioRulesError("scenario_rules_executable_invalid")
    for key in ("required", "optional"):
        values = translation.get(key)
        if not isinstance(values, list):
            raise ScenarioRulesError("scenario_rules_argv_invalid")
        for raw in values:
            item = _mapping(raw, "scenario_rules_argv_binding_invalid")
            if set(item) - {"flag", "type", "from", "authority"} or not {"flag", "type", "from", "authority"}.issubset(item):
                raise ScenarioRulesError("scenario_rules_argv_binding_invalid")
            if not isinstance(item["flag"], str) or not item["flag"].startswith("--") or item["type"] not in _ALLOWED_TYPES:
                raise ScenarioRulesError("scenario_rules_argv_binding_invalid")
            source = str(item["from"])
            if not source.startswith("context.") or source[8:] not in bindings or item["authority"] not in _ALLOWED_AUTHORITIES:
                raise ScenarioRulesError("scenario_rules_argv_binding_invalid")
    applicability = root.get("applicability", {})
    if not isinstance(applicability, Mapping) or set(applicability) - {"minimum_agent_version", "conditions"}:
        raise ScenarioRulesError("scenario_rules_applicability_invalid")
    if "minimum_agent_version" in applicability and not _SEMVER_RE.fullmatch(str(applicability["minimum_agent_version"])):
        raise ScenarioRulesError("scenario_rules_applicability_invalid")
    conditions = applicability.get("conditions", [])
    if not isinstance(conditions, list) or len(conditions) > 32:
        raise ScenarioRulesError("scenario_rules_applicability_invalid")
    for condition in conditions:
        if not isinstance(condition, Mapping) or not isinstance(condition.get("from"), str) or not _PROVIDER_RE.fullmatch(condition["from"]):
            raise ScenarioRulesError("scenario_rules_applicability_invalid")
        if condition.get("type") == "semver":
            if set(condition) - {"from", "type", "minimum", "maximum_exclusive"} or not any(key in condition for key in ("minimum", "maximum_exclusive")):
                raise ScenarioRulesError("scenario_rules_applicability_invalid")
            if any(not _SEMVER_RE.fullmatch(str(condition[key])) for key in ("minimum", "maximum_exclusive") if key in condition):
                raise ScenarioRulesError("scenario_rules_applicability_invalid")
        elif condition.get("type") == "string":
            if set(condition) != {"from", "type", "one_of"} or not isinstance(condition.get("one_of"), list) or not condition["one_of"] or any(not isinstance(item, str) for item in condition["one_of"]):
                raise ScenarioRulesError("scenario_rules_applicability_invalid")
        else:
            raise ScenarioRulesError("scenario_rules_applicability_invalid")
    receipt = _mapping(root.get("receipt"), "scenario_rules_receipt_invalid")
    if not isinstance(receipt.get("schema"), str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,127}", receipt["schema"]) or receipt.get("source") != "stdout" or receipt.get("framing") != "single-json-line":
        raise ScenarioRulesError("scenario_rules_receipt_invalid")
    execution = root.get("execution")
    if execution is not None:
        if not isinstance(execution, Mapping) or set(execution) != {"replay_policy", "operation_id"} or execution.get("replay_policy") != "never":
            raise ScenarioRulesError("scenario_rules_execution_invalid")
        if execution.get("operation_id") not in {"command.inputs." + item["name"] for item in required}:
            raise ScenarioRulesError("scenario_rules_operation_id_invalid")
    return root


def load_rules_file(path: str | Path, *, expected_sha256: str, expected_size: int) -> dict[str, Any]:
    file_path = Path(path)
    if file_path.is_symlink() or not file_path.is_file():
        raise ScenarioRulesError("scenario_rules_file_missing")
    try:
        raw = file_path.read_bytes()
    except OSError as exc:
        raise ScenarioRulesError("scenario_rules_file_unreadable") from exc
    if len(raw) != expected_size or hashlib.sha256(raw).hexdigest() != _sha(expected_sha256, "scenario_rules_sha256_invalid"):
        raise ScenarioRulesError("scenario_rules_integrity_mismatch")
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ScenarioRulesError("scenario_rules_json_invalid") from exc
    return validate_rules(value)


def _value(context: Mapping[str, Any], source: str) -> Any:
    if not source.startswith("context."):
        raise ScenarioRulesError("scenario_rules_binding_invalid")
    field = source[8:]
    if not _FIELD_RE.fullmatch(field):
        raise ScenarioRulesError("scenario_rules_binding_invalid")
    return context.get(field)


def bind_context(
    rules: Mapping[str, Any],
    *,
    command_inputs: Mapping[str, Any],
    providers: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """Evaluate the catalog's provider bindings without scenario knowledge."""
    root = validate_rules(rules)
    result: dict[str, Any] = {}
    for name, expression in root["context"]["bindings"].items():
        selected = None
        for alternative in str(expression).split("|"):
            parts = alternative.split(".")
            if parts[:2] == ["command", "inputs"] and len(parts) == 3:
                selected = command_inputs.get(parts[2])
            elif len(parts) == 2 and parts[0] in providers:
                selected = providers[parts[0]].get(parts[1])
            if selected is not None and selected != "":
                break
        result[str(name)] = selected
    return result


def _typed(value: Any, kind: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 4096 or "\x00" in value:
        raise ScenarioRulesError("scenario_rules_context_value_invalid")
    result = value if kind == "string" else value.strip()
    if kind == "semver" and not _SEMVER_RE.fullmatch(result):
        raise ScenarioRulesError("scenario_rules_context_semver_invalid")
    if kind == "path" and (not Path(result).is_absolute() or Path(result).is_symlink()):
        raise ScenarioRulesError("scenario_rules_context_path_invalid")
    if kind == "reference" and not (Path(result).is_absolute() or result.startswith("https://")):
        raise ScenarioRulesError("scenario_rules_context_reference_invalid")
    if kind == "url" and not re.fullmatch(r"https?://[^\s]+", result):
        raise ScenarioRulesError("scenario_rules_context_url_invalid")
    return result


def translate_argv(rules: Mapping[str, Any], *, entrypoint: Path, context: Mapping[str, Any]) -> list[str]:
    root = validate_rules(rules)
    argv = [str(entrypoint)]
    translation = root["argv_translation"]
    for item in translation["required"] + translation["optional"]:
        value = _value(context, str(item["from"]))
        if value is None or value == "":
            if item in translation["required"]:
                raise ScenarioRulesError("scenario_rules_required_context_missing")
            continue
        argv.extend([str(item["flag"]), _typed(value, str(item["type"]))])
    return argv


def command_identity(rules: Mapping[str, Any]) -> tuple[str, ...]:
    root = validate_rules(rules)
    return tuple(str(item) for item in root["command"]["tokens"])


def validate_command_inputs(rules: Mapping[str, Any], value: Mapping[str, Any]) -> dict[str, Any]:
    root = validate_rules(rules)
    if not isinstance(value, Mapping):
        raise ScenarioRulesError("scenario_rules_input_invalid")
    inputs = root["command"]["inputs"]
    required = {str(item["name"]): item for item in inputs["required"]}
    optional = {str(item["name"]): item for item in inputs["optional"]}
    if set(value) - set(required) - set(optional) or set(required) - set(value):
        raise ScenarioRulesError("scenario_rules_input_invalid")
    result: dict[str, Any] = {}
    for name, item in {**required, **optional}.items():
        if name not in value:
            continue
        result[name] = _typed(value[name], str(item["type"]))
    return result


def capability_id(rules: Mapping[str, Any]) -> str:
    root = validate_rules(rules)
    return str(root["module"]["id"]).replace("-", "_")


def load_local_command_rules(config: Any, *, catalog_root: Path | None = None, active_rows: list[Mapping[str, Any]] | None = None, expected_catalog_sha256: str | None = None) -> list[dict[str, Any]]:
    """Read only verified rules from the active local scenario catalog.

    No network fetch or state mutation is allowed here.  A rules command is
    therefore visible to CLI construction only after scenario sync has left a
    complete local catalog closure.
    """
    try:
        from mcd_agent.scenario_sync import read_runtime, runtime_root

        expected = _sha(expected_catalog_sha256, "scenario_rules_catalog_pin_invalid") if expected_catalog_sha256 is not None else None
        runtime = read_runtime(config, verify_objects=False) if catalog_root is None else {"scenarios": active_rows or []}
        root = runtime_root(config) if catalog_root is None else catalog_root
        if not expected and catalog_root is None and not runtime and (root / "manifest.json").exists():
            # A damaged selection record is not permission to run history.
            return []
    except Exception:
        return []
    records: list[dict[str, Any]] = []
    candidates: list[tuple[Path, Mapping[str, Any] | None]] = []
    for row in runtime.get("scenarios", []):
        if isinstance(row, Mapping) and isinstance(row.get("scenario_catalog"), str):
            catalog_path = Path(str(row["scenario_catalog"]))
            if catalog_path.is_absolute():
                candidates.append((catalog_path, row))
            elif row.get("scenario_catalog_integrity"):
                candidates.append((root / str(row["id"]) / str(row["version"]) / "bundle" / "manifest.json", row))
    # A preinstalled/manual bundle is valid without MCC state-sync metadata.
    # Discover only local manifests; never fetch a remote catalog while the
    # CLI parser is being built.
    try:
        candidates.extend((path, None) for path in root.rglob("manifest.json") if path != root / "manifest.json")
    except OSError:
        pass
    seen: set[str] = set()
    for catalog_path, row in candidates:
        if str(catalog_path) in seen:
            continue
        seen.add(str(catalog_path))
        try:
            manifest_raw = catalog_path.read_bytes()
            manifest = json.loads(manifest_raw.decode("utf-8"))
            if not isinstance(manifest, Mapping) or manifest.get("schema") != "mcc-mcd-scenario-manifest-v1":
                continue
            rules_ref = manifest.get("command_rules")
            catalog_ref = manifest.get("scenario_catalog")
            if not isinstance(rules_ref, Mapping) or not isinstance(catalog_ref, str):
                continue
            standalone_path = catalog_path.parent / _safe_relative(catalog_ref, "scenario_rules_catalog_invalid")
            standalone_raw = standalone_path.read_bytes()
            if isinstance(row, Mapping) and row.get("scenario_catalog_integrity"):
                pin = row["scenario_catalog_integrity"]
                if len(standalone_raw) != pin["size"] or hashlib.sha256(standalone_raw).hexdigest() != _sha(pin["sha256"], "scenario_rules_catalog_invalid"):
                    raise ScenarioRulesError("scenario_rules_bundle_integrity_mismatch")
            standalone = json.loads(standalone_raw)
            if not isinstance(standalone, Mapping) or standalone.get("schema") != "mcc-standalone-scenario-manifest-v1":
                raise ScenarioRulesError("scenario_rules_bundle_invalid")
            publication = standalone.get("publication")
            if not isinstance(publication, Mapping) or publication.get("status") not in {"published", "active", "verified", "ready"}:
                raise ScenarioRulesError("scenario_rules_bundle_not_published")
            files = standalone.get("files")
            entrypoint = standalone.get("entrypoint")
            if not isinstance(files, list) or not isinstance(entrypoint, Mapping) or entrypoint.get("executable") is not True:
                raise ScenarioRulesError("scenario_rules_bundle_invalid")
            for item in files:
                if not isinstance(item, Mapping):
                    raise ScenarioRulesError("scenario_rules_bundle_invalid")
                relative = _safe_relative(item.get("path"), "scenario_rules_bundle_invalid")
                file_path = standalone_path.parent / relative
                expected_size = item.get("size")
                expected_sha = _sha(item.get("sha256"), "scenario_rules_bundle_invalid")
                if type(expected_size) is not int or not file_path.is_file() or file_path.is_symlink() or file_path.stat().st_size != expected_size or hashlib.sha256(file_path.read_bytes()).hexdigest() != expected_sha:
                    raise ScenarioRulesError("scenario_rules_bundle_integrity_mismatch")
            rules_rel = _safe_relative(rules_ref.get("file"), "scenario_rules_file_invalid")
            rules_path = catalog_path.parent / rules_rel
            rules = load_rules_file(
                rules_path,
                expected_sha256=str(rules_ref.get("sha256") or ""),
                expected_size=int(rules_ref.get("size") or 0),
            )
            executable = rules["argv_translation"]["executable"]
            entrypoint_rel = _safe_relative(entrypoint.get("path"), "scenario_rules_entrypoint_invalid")
            matches = [item for item in files if item.get("path") == entrypoint_rel]
            if len(matches) != 1 or executable["path"] != entrypoint_rel or _sha(executable["sha256"], "scenario_rules_executable_invalid") != _sha(matches[0].get("sha256"), "scenario_rules_executable_invalid") or executable["size"] != matches[0].get("size"):
                raise ScenarioRulesError("scenario_rules_executable_binding_mismatch")
            package_path = standalone_path.parent / str(entrypoint.get("path") or "")
            if isinstance(row, Mapping) and (package_path.stat().st_size != row["package"]["size"] or hashlib.sha256(package_path.read_bytes()).hexdigest() != _sha(row["package"]["sha256"], "scenario_rules_executable_invalid")):
                raise ScenarioRulesError("scenario_rules_executable_binding_mismatch")
            records.append({
                "rules": rules,
                "scenario_id": str(row.get("id") if isinstance(row, Mapping) else manifest.get("id") or standalone.get("scenario_id") or rules["module"]["id"]),
                "scenario_revision": str(row.get("version") if isinstance(row, Mapping) else manifest.get("version") or catalog_path.parent.name),
                "package_path": package_path,
                "catalog_path": standalone_path,
                "bundle_manifest_path": catalog_path,
                "catalog_sha256": hashlib.sha256(standalone_raw).hexdigest(),
                "bundle_manifest_sha256": hashlib.sha256(manifest_raw).hexdigest(),
                "rules_sha256": _sha(rules_ref["sha256"], "scenario_rules_sha256_invalid"),
                "runtime_selected": isinstance(row, Mapping),
                "upgrade_transition": dict(row.get("upgrade_transition") or {}) if isinstance(row, Mapping) and isinstance(row.get("upgrade_transition"), Mapping) else {},
            })
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError, ScenarioRulesError):
            continue
    grouped: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for record in records:
        if expected and record["catalog_sha256"] != expected:
            continue
        pinned = [row for row in runtime.get("scenarios", []) if row.get("id") == record["scenario_id"]
                  and (row.get("scenario_catalog_integrity") or Path(str(row.get("scenario_catalog") or "")).is_absolute())]
        if not expected and pinned and not record["runtime_selected"]:
            # Exact pinned bytes may be manually cached at another location.
            # A different historical revision is never a fallback for a
            # missing/corrupt currently selected publication.
            matching = [row for row in pinned if row.get("version") == record["scenario_revision"]
                        and row.get("scenario_catalog_integrity")
                        and _sha(row["scenario_catalog_integrity"]["sha256"], "scenario_rules_catalog_invalid") == record["catalog_sha256"]
                        and _sha(row["package"]["sha256"], "scenario_rules_executable_invalid") == _sha(record["rules"]["argv_translation"]["executable"]["sha256"], "scenario_rules_executable_invalid")]
            if not matching:
                continue
            record["runtime_selected"] = True
            record["upgrade_transition"] = dict(matching[0].get("upgrade_transition") or {})
        grouped.setdefault(command_identity(record["rules"]), []).append(record)
    selected = []
    for group in grouped.values():
        active = [record for record in group if record["runtime_selected"]]
        choices = active or group
        identities = {(record["scenario_id"], record["scenario_revision"], record["catalog_sha256"], record["bundle_manifest_sha256"], record["rules_sha256"]) for record in choices}
        if len(identities) == 1:
            selected.append(choices[0])
    return selected
