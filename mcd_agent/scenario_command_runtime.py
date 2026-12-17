"""Generic runtime for commands declared by a verified scenario rules sidecar."""

from __future__ import annotations

import hashlib
import json
import os
from contextlib import nullcontext
import sqlite3
import tempfile
import time
from pathlib import Path
from typing import Any, Mapping

from mcd_agent import mautic_upgrade_release as releases
from mcd_agent.commercial_self_hosted import ExternalProcessPolicy, RunnerExecutionError, RunnerTimeoutError
from mcd_agent.scenario_context import provide
from mcd_agent.scenario_rules import (
    ScenarioRulesError,
    bind_context,
    capability_id,
    command_identity,
    load_local_command_rules,
    load_rules_file,
    translate_argv,
    validate_command_inputs,
    _safe_relative,
)
from mcd_agent.state_db import connect_state_db


def _semver(value: object) -> tuple[int, int, int] | None:
    try:
        parts = tuple(int(part) for part in str(value).split("."))
    except (TypeError, ValueError):
        return None
    return parts if len(parts) == 3 else None


def _materialize(record: Mapping[str, Any]) -> tuple[tempfile.TemporaryDirectory[str], dict[str, Any], Path, Path, Path | None, Path | None]:
    catalog_path = Path(str(record["catalog_path"]))
    catalog_raw = catalog_path.read_bytes()
    if hashlib.sha256(catalog_raw).hexdigest() != record["catalog_sha256"]:
        raise ScenarioRulesError("scenario_rules_bundle_integrity_mismatch")
    manifest = json.loads(catalog_raw)
    if not isinstance(manifest, Mapping) or manifest.get("schema") != "mcc-standalone-scenario-manifest-v1":
        raise ScenarioRulesError("scenario_rules_bundle_invalid")
    publication = manifest.get("publication")
    if not isinstance(publication, Mapping) or publication.get("status") not in {"published", "active", "verified", "ready"}:
        raise ScenarioRulesError("scenario_rules_bundle_not_published")
    entrypoint_ref = manifest.get("entrypoint")
    if not isinstance(entrypoint_ref, Mapping) or entrypoint_ref.get("executable") is not True:
        raise ScenarioRulesError("scenario_rules_entrypoint_not_executable")
    stage = tempfile.TemporaryDirectory(prefix="mcd-scenario-")
    root = Path(stage.name)
    copied: dict[str, Path] = {}
    try:
        for item in manifest.get("files", []):
            if not isinstance(item, Mapping):
                raise ScenarioRulesError("scenario_rules_bundle_invalid")
            relative = _safe_relative(item.get("path"), "scenario_rules_bundle_invalid")
            if relative in copied:
                raise ScenarioRulesError("scenario_rules_bundle_invalid")
            source = catalog_path.parent / relative
            if source.is_symlink() or not source.is_file() or not source.resolve().is_relative_to(catalog_path.parent.resolve()):
                raise ScenarioRulesError("scenario_rules_bundle_missing_file")
            raw = source.read_bytes()
            if type(item.get("size")) is not int or len(raw) != item["size"] or hashlib.sha256(raw).hexdigest() != str(item.get("sha256") or ""):
                raise ScenarioRulesError("scenario_rules_bundle_integrity_mismatch")
            destination = root / relative
            destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            destination.write_bytes(raw)
            destination.chmod(0o700 if item.get("executable") is True or relative == str(manifest["entrypoint"]["path"]) else 0o600)
            copied[relative] = destination
        entrypoint_rel = str(manifest["entrypoint"]["path"])
        entrypoint = copied.get(entrypoint_rel)
        bundle_manifest_path = Path(str(record.get("bundle_manifest_path") or ""))
        bundle_raw = bundle_manifest_path.read_bytes()
        if hashlib.sha256(bundle_raw).hexdigest() != record["bundle_manifest_sha256"]:
            raise ScenarioRulesError("scenario_rules_bundle_integrity_mismatch")
        bundle_manifest = json.loads(bundle_raw)
        rules_ref = bundle_manifest.get("command_rules") if isinstance(bundle_manifest, Mapping) else None
        rules_rel = _safe_relative(rules_ref.get("file"), "scenario_rules_file_invalid") if isinstance(rules_ref, Mapping) else ""
        rules_source = bundle_manifest_path.parent / rules_rel if rules_rel else None
        rules_path = root / rules_rel if rules_rel else None
        if entrypoint is None or rules_path is None or rules_source is None or not rules_source.is_file():
            raise ScenarioRulesError("scenario_rules_bundle_invalid")
        rules_raw = rules_source.read_bytes()
        rules_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        rules_path.write_bytes(rules_raw)
        rules_path.chmod(0o600)
        rules = load_rules_file(rules_path, expected_sha256=str(rules_ref.get("sha256") or ""), expected_size=int(rules_ref.get("size") or 0))
        binding = rules["argv_translation"]["executable"]
        if rules != record["rules"] or binding["path"] != entrypoint_rel or hashlib.sha256(entrypoint.read_bytes()).hexdigest() != str(binding["sha256"]).removeprefix("sha256:") or entrypoint.stat().st_size != binding["size"]:
            raise ScenarioRulesError("scenario_rules_executable_binding_mismatch")
        patch_ref = manifest.get("patch_catalog")
        patch_rel = str(patch_ref.get("path") or "") if isinstance(patch_ref, Mapping) else str(patch_ref or "")
        patch_catalog = copied.get(patch_rel)
        zip_catalog = next((path for name, path in copied.items() if name.endswith("zip-artifact-catalog.json")), None)
        (root / "standalone-manifest.json").write_bytes(catalog_raw)
        return stage, {"manifest": manifest, "rules": rules}, entrypoint, rules_path, patch_catalog, zip_catalog
    except Exception:
        stage.cleanup()
        raise


def _transition_candidates(transition: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    raw = transition.get("eligible_targets") or transition.get("candidates") or transition.get("eligible")
    return [item for item in raw if isinstance(item, Mapping)] if isinstance(raw, list) else []


def _status_ok(value: Any, accepted: set[str]) -> bool:
    return isinstance(value, Mapping) and str(value.get("status") or "").strip().lower() in accepted


def _check_applicability(rules: Mapping[str, Any], providers: Mapping[str, Any]) -> None:
    from mcd_agent import __version__
    applicability = rules.get("applicability") or {}
    minimum = applicability.get("minimum_agent_version")
    if minimum and (_semver(__version__) or (0, 0, 0)) < _semver(minimum):
        raise ScenarioRulesError("scenario_rules_agent_version_unavailable")
    for condition in applicability.get("conditions", []):
        parts = condition["from"].split(".")
        observed = providers.get(parts[-1]) if parts[0] in {"selected_instance", "runtime"} and len(parts) == 2 else None
        if condition["type"] == "string":
            accepted = observed in condition["one_of"]
        else:
            parsed = _semver(observed)
            accepted = parsed is not None and ("minimum" not in condition or parsed >= _semver(condition["minimum"])) and ("maximum_exclusive" not in condition or parsed < _semver(condition["maximum_exclusive"]))
        if not accepted:
            raise ScenarioRulesError("scenario_rules_not_applicable")


def _transition_candidate_ok(candidate: Mapping[str, Any], *, source_version: str, target: str) -> bool:
    if str(candidate.get("status") or "eligible").strip().lower() not in {"eligible", "published", "active", "ready"}:
        return False
    if str(candidate.get("source_version") or source_version) != source_version:
        return False
    for names, accepted in (
        (("scenario", "standalone_scenario"), {"published", "active", "verified", "ready"}),
        (("matrix", "compatibility_matrix"), {"compatible", "published", "active", "verified", "ready"}),
        (("asset", "assets"), {"published", "active", "verified", "ready"}),
        (("preflight", "upgrade_preflight"), {"ready", "succeeded", "passed", "pass"}),
    ):
        evidence = next((candidate.get(name) for name in names if candidate.get(name) is not None), None)
        if not isinstance(evidence, Mapping) or not _status_ok(evidence, accepted):
            return False
        if str(evidence.get("source_version") or source_version) != source_version or str(evidence.get("target_version") or target) != target:
            return False
    return True


def _resolve_target(manifest: Mapping[str, Any], transition: Mapping[str, Any], source_version: str, install_type: str, requested: str, *, allow_current: bool = False, same_line_only: bool = False) -> str | None:
    source = _semver(source_version)
    if source is None:
        raise ScenarioRulesError("scenario_rules_source_version_invalid")
    candidates: list[str] = []
    transition_values = _transition_candidates(transition)
    source_items = transition_values if transition_values else [item for item in manifest.get("targets", []) if isinstance(item, Mapping)]
    for item in source_items:
        if not isinstance(item, Mapping):
            continue
        target = str(item.get("target_version") or item.get("version") or "").strip()
        parsed = _semver(target)
        if parsed is None or parsed < source or parsed == source and not allow_current:
            continue
        if same_line_only and parsed[:2] != source[:2]:
            continue
        source_line = str(item.get("source_line") or "").strip()
        if source_line and source_line != f"{source[0]}.{source[1]}":
            continue
        types = item.get("install_types") or item.get("install_type")
        if isinstance(types, str):
            types = [types]
        if isinstance(types, list) and types and install_type not in types:
            continue
        if transition_values and not _transition_candidate_ok(item, source_version=source_version, target=target):
            continue
        candidates.append(target)
    if requested:
        return requested if requested in candidates else None
    return max(candidates, key=lambda value: _semver(value) or (0, 0, 0), default=None)


def launch(*, rules: Mapping[str, Any], entrypoint: Path, command_inputs: Mapping[str, Any], providers: Mapping[str, Mapping[str, Any]], runner: Any, cwd: str) -> Mapping[str, Any]:
    context = bind_context(rules, command_inputs=command_inputs, providers=providers)
    argv = translate_argv(rules, entrypoint=entrypoint, context=context)
    result = runner.run_typed_cli(argv=argv, cwd=cwd, receipt_schema=str(rules["receipt"]["schema"]))
    receipt = result.get("runner") if isinstance(result, Mapping) else None
    failure_details = {"runner": dict(result)} if isinstance(result, Mapping) else {}
    if isinstance(result, Mapping) and isinstance(result.get("runner_evidence"), Mapping):
        failure_details["runner_evidence"] = dict(result["runner_evidence"])
    if not isinstance(receipt, Mapping):
        return {"status": "failed", "reason": "scenario_terminal_receipt_missing", **failure_details}
    status = str(receipt.get("status") or "").strip().lower()
    if status not in {"succeeded", "failed"}:
        reason = "scenario_terminal_receipt_bounded" if receipt.get("evidence") == "bounded" else "scenario_terminal_receipt_status_invalid"
        return {"status": "failed", "reason": reason, **failure_details}
    return {"status": status, "runner": result, "terminal_receipt": dict(receipt)}


def _run_once(config: Any, record: Mapping[str, Any], value: Mapping[str, Any], operation) -> Mapping[str, Any]:
    """Persist intent before exec; an interrupted operation is never replayed."""
    policy = record["rules"].get("execution")
    if policy is None:
        return operation()
    operation_id = value[str(policy["operation_id"]).removeprefix("command.inputs.")]
    key = "scenario_command:" + hashlib.sha256(
        json.dumps([record["rules"]["module"]["id"], operation_id], separators=(",", ":")).encode()
    ).hexdigest()
    binding = hashlib.sha256(json.dumps({
        "input": dict(value), "rules": record["rules"], "catalog": record["catalog_sha256"],
        "bundle": record["bundle_manifest_sha256"],
    }, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    conn = connect_state_db(config.state_db_path)
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS runtime_sync (key TEXT PRIMARY KEY, payload_json TEXT NOT NULL, updated_at REAL NOT NULL)")
        conn.execute("BEGIN IMMEDIATE")
        old = conn.execute("SELECT payload_json FROM runtime_sync WHERE key=?", (key,)).fetchone()
        if old:
            conn.rollback()
            saved = json.loads(old[0])
            if saved.get("binding_sha256") != binding:
                return {"status": "failed", "reason": "scenario_operation_binding_mismatch", "no_replay": True}
            if saved.get("phase") == "terminal" and isinstance(saved.get("result"), Mapping):
                return {**saved["result"], "no_replay": True}
            return {"status": "failed", "reason": "scenario_operation_outcome_unknown", "no_replay": True}
        started = {"phase": "started", "binding_sha256": binding,
                   "instance_uid": value["instance_uid"], "operation_id": operation_id}
        if record["rules"]["module"]["id"] == "mautic-upgrade":
            from mcd_agent.update_admission import _pid_start_time
            started.update(executor_pid=os.getpid(), pid_start_time=_pid_start_time(os.getpid()))
        conn.execute("INSERT INTO runtime_sync(key,payload_json,updated_at) VALUES(?,?,?)", (key, json.dumps(started), time.time()))
        conn.commit()
        result = dict(operation())
        # Execution adds scoped upgrade facts to this existing intent. Retain
        # them at terminalization instead of overwriting them with its pre-exec
        # snapshot; a later explicit recovery must be able to verify the scope.
        current = conn.execute("SELECT payload_json FROM runtime_sync WHERE key=?", (key,)).fetchone()
        current = json.loads(current[0]) if current else {}
        if current.get("binding_sha256") == binding and isinstance(current.get("upgrade_context"), dict):
            started["upgrade_context"] = current["upgrade_context"]
        conn.execute("UPDATE runtime_sync SET payload_json=?,updated_at=? WHERE key=?", (
            json.dumps({**started, "phase": "terminal", "result": result}), time.time(), key))
        conn.commit()
        return result
    finally:
        conn.close()


def _bind_upgrade_context(config, record, value, providers, target, *, resume=None):
    """Enrich the existing execution intent; do not create another registry."""
    policy = record["rules"].get("execution")
    if record["rules"]["module"]["id"] != "mautic-upgrade" or policy is None:
        raise ScenarioRulesError("scenario_upgrade_execution_intent_required")
    operation_id = value[str(policy["operation_id"]).removeprefix("command.inputs.")]
    key = "scenario_command:" + hashlib.sha256(json.dumps(
        ["mautic-upgrade", operation_id], separators=(",", ":")).encode()).hexdigest()
    conn = connect_state_db(config.state_db_path)
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT payload_json FROM runtime_sync WHERE key=?", (key,)).fetchone()
            saved = json.loads(row[0]) if row else {}
            if (saved.get("phase") != "started" or saved.get("instance_uid") != value["instance_uid"]
                    or saved.get("operation_id") != operation_id):
                raise ScenarioRulesError("scenario_upgrade_execution_intent_mismatch")
            saved["upgrade_context"] = {"source_version": resume["resume_source_version"] if resume else providers["source_version"],
                "target_version": target, "root": providers["application_root"],
                **{name: providers[name] for name in ("project_root", "console_relative_path", "php_bin", "run_as_user") if name in providers}}
            if resume:
                saved["upgrade_context"].update(resume_from_run=resume["resume_from_run"],
                    cached_source_version=providers["source_version"])
            conn.execute("UPDATE runtime_sync SET payload_json=?,updated_at=? WHERE key=?",
                (json.dumps(saved), time.time(), key))
    finally:
        conn.close()


def execute(job: Mapping[str, Any], *, config: Any, scenario_downloader: Any = None, scenario_resolver: Any = None, inventory_rescan: Any = None) -> Mapping[str, Any]:
    """Execute one command selected solely from the local verified rules registry."""
    command = str((job.get("command") or {}).get("command_id") or "")
    requested_capability = str((job.get("capability") or {}).get("capability_id") or "")
    record = None
    expected = job.get("scenario_catalog_sha256")
    records = load_local_command_rules(config, expected_catalog_sha256=expected) if expected is not None else load_local_command_rules(config)
    for candidate in records:
        rules = candidate["rules"]
        if requested_capability == capability_id(rules) and command == command_identity(rules)[-1]:
            record = candidate
            break
    if record is None:
        return {"status": "failed", "reason": "scenario_command_pin_unavailable" if expected is not None else "scenario_command_not_registered"}
    try:
        value = validate_command_inputs(record["rules"], job.get("input") or {})
        deletion = record["rules"].get("receipt", {}).get("schema") == "mcc-mautic-delete-terminal-receipt-v1"
        def operation():
            if not deletion:
                return _execute_record(record, value, job, config)
            from mcd_agent.instance_inventory_reconcile import capture_inventory
            snapshot = capture_inventory(config)
            return {**_execute_record(record, value, job, config), "_inventory_before": snapshot}
        result = dict(_run_once(config, record, value, operation))
        inventory_before = result.pop("_inventory_before", None)
        policy = record["rules"].get("execution")
        operation_id = value[str(policy["operation_id"]).removeprefix("command.inputs.")] if policy else str(job.get("job_id") or job.get("command_id") or "scenario")
        envelope = {**result, "scenario": {
                    "id": record["scenario_id"], "revision": record["scenario_revision"],
                    "entrypoint_sha256": str(record["rules"]["argv_translation"]["executable"]["sha256"]).removeprefix("sha256:"),
                    "rules_sha256": record["rules_sha256"], "catalog_sha256": record["catalog_sha256"],
                    "manifest_sha256": record["bundle_manifest_sha256"],
                }, "binding": {
                    "instance_uid": value["instance_uid"], "operation_id": operation_id,
                    "input_sha256": hashlib.sha256(json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
                }}
        if deletion and result.get("status") == "succeeded":
            import socket
            terminal = result.get("terminal_receipt")
            terminal = terminal if isinstance(terminal, Mapping) else {}
            scope = terminal.get("scope")
            scope = scope if isinstance(scope, Mapping) else {}
            folder = terminal.get("deleted_folder")
            folder = folder if isinstance(folder, Mapping) else {}
            if (terminal.get("schema") == "mcc-mautic-delete-terminal-receipt-v1"
                    and terminal.get("operation") == "delete" and terminal.get("mode") == "apply"
                    and terminal.get("status") == "succeeded" and type(terminal.get("exit_code")) is int
                    and terminal["exit_code"] == 0 and terminal.get("run_id") == value.get("run_id")
                    and scope.get("instance_uid") == value["instance_uid"]
                    and scope.get("host_address") == value.get("host_address")
                    and scope.get("host_name") == socket.gethostname()
                    and folder.get("decision") in {"deleted", "already_absent"}
                    and folder.get("path") == scope.get("root")
                    and value.get('expected_root', scope.get('root')) == scope.get('root')
                    and value.get('expected_domain', scope.get('domain')) == scope.get('domain')
                    and isinstance(inventory_before, list)):
                from mcd_agent.instance_inventory_reconcile import reconcile_deleted_root
                try:
                    from mcd_agent.instance_identity import remove_retired_instance_record
                    envelope["artifact_metadata_cleanup"] = remove_retired_instance_record(
                        str(scope["root"]), instance_uid=str(value["instance_uid"]),
                        primary_domain=str(scope.get("domain") or ""))
                except Exception as exc:
                    envelope["artifact_metadata_cleanup"] = {
                        "status": "pending", "reason": "artifact_metadata_cleanup_failed",
                        "error_type": type(exc).__name__}
                try:
                    envelope["reconciliation"] = reconcile_deleted_root(
                        config, before=inventory_before, root=scope["root"],
                        instance_uid=str(value["instance_uid"]), domain=str(scope.get("domain") or ""))
                except Exception as exc:
                    envelope["reconciliation"] = {"status": "pending", "reason": "deleted_placement_reconciliation_failed", "error_type": type(exc).__name__}
            elif terminal.get("mode") != "preflight":
                envelope["reconciliation"] = {"status": "pending", "reason": "deleted_placement_terminal_binding_invalid"}
        elif (result.get("status") == "succeeded" or record["rules"]["module"]["id"] == "mautic-upgrade" and (result.get("terminal_receipt") or {}).get("status") == "succeeded") and not result.get("no_replay") and (result.get("terminal_receipt") or {}).get("mutation_started", True):
            from mcd_agent.state_push import sync_patch_inventory_after_operation
            try:
                if record["rules"]["module"]["id"] == "mautic-upgrade":
                    from mcd_agent.mautic_upgrade_runtime import reconcile_selected
                    envelope["reconciliation"] = reconcile_selected(config, str(value["instance_uid"]), operation_id)
                else:
                    envelope["reconciliation"] = sync_patch_inventory_after_operation(
                        config, reason="instance-runtime-scenario", instance_uid=str(value["instance_uid"]))
            except Exception as exc:
                # The executable has already finished. Never lose its terminal
                # evidence or rerun it because a later state push is unavailable.
                envelope["reconciliation"] = {"status": "pending", "reason": "scenario_state_sync_failed", "error_type": type(exc).__name__}
        return envelope
    except (ScenarioRulesError, OSError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
        return {"status": "failed", "reason": getattr(exc, "code", "scenario_command_admission_failed")}


def _execute_record(record: Mapping[str, Any], value: Mapping[str, Any], job: Mapping[str, Any], config: Any) -> Mapping[str, Any]:
    maintenance = {}
    try:
        expressions = record["rules"]["context"]["bindings"].values()
        from mcd_agent.scenario_context import required_provider_fields
        fields = required_provider_fields(record["rules"])
        uses_target = any(part.startswith("target_resolver.") for expression in expressions for part in expression.split("|"))
        is_upgrade = uses_target and record["rules"]["module"]["id"] == "mautic-upgrade"
        catalog_raw = Path(str(record["catalog_path"])).read_bytes()
        if is_upgrade and hashlib.sha256(catalog_raw).hexdigest() != record["catalog_sha256"]:
            raise ScenarioRulesError("scenario_rules_bundle_integrity_mismatch")
        catalog_manifest = json.loads(catalog_raw)
        if not isinstance(catalog_manifest, Mapping):
            raise ScenarioRulesError("scenario_rules_bundle_invalid")
        line_targets = is_upgrade and releases.uses_line_targets(catalog_manifest)
        if line_targets:
            fields.update(("database_host", "database_name", "database_port", "table_prefix"))
        inventory_scope = record["rules"]["context"].get("inventory")
        scope_options = {}
        if inventory_scope is not None:
            scope_options = {"include_retired": True,
                "expected_root": value[inventory_scope["expected_root"].removeprefix("command.inputs.")],
                "expected_domain": value[inventory_scope["expected_domain"].removeprefix("command.inputs.")]}
        providers = {}
        if fields or inventory_scope is not None:
            providers = provide(config, str(value["instance_uid"]), required_fields=fields, **scope_options)
        _check_applicability(record["rules"], providers)
        requested_target = str(value.get("target") or "")
        resume = {}
        if value.get("resume_from_run"):
            if (record["rules"]["module"]["id"] != "mautic-upgrade"
                    or value["resume_from_run"] == value.get("run_id")):
                raise ScenarioRulesError("upgrade_resume_run_invalid")
            from mcd_agent.mautic_upgrade_runtime import resume_context
            resume = resume_context(config, str(value["instance_uid"]), value["resume_from_run"], providers, requested_target)
        target = None
        release_fields = {}
        if line_targets:
            target, release_fields = releases.select_target(config, catalog_manifest, providers, requested_target,
                                                             resume, scenario=record)
        elif uses_target:
            target = _resolve_target(catalog_manifest, record.get("upgrade_transition") or {},
                                     providers["source_version"], providers["install_type"], requested_target,
                                     allow_current=bool(resume), same_line_only=is_upgrade)
        if uses_target and not target:
            reason = "downgrade_forbidden" if requested_target and (_semver(requested_target) is not None and _semver(requested_target) <= (_semver(providers["source_version"]) or (0, 0, 0))) else "no_eligible_published_scenario"
            return {"status": "no_update_available", "current_version": providers["source_version"], "requested_target": requested_target or None, "resolved_target": None, "reason": reason, "no_op": True}
        upgrade_source = resume.get("resume_source_version") or providers.get("source_version")
        cross_line = is_upgrade and _semver(upgrade_source)[:2] != _semver(target)[:2]
        if cross_line and not line_targets:
            raise ScenarioRulesError("upgrade_transition_line_route_required")
        stage, bundle, entrypoint, _rules_path, patch_catalog, zip_catalog = _materialize(record)
        try:
            if cross_line:
                # An exact old cache pin can identify an artifact, but cannot
                # stand in for the operation currently advertised to MCC.
                active = next((row for row in load_local_command_rules(config)
                               if row["rules"]["module"]["id"] == "mautic-upgrade"), None)
                pins = ("catalog_sha256", "rules_sha256", "bundle_manifest_sha256")
                if active is None or any(active[key] != record[key] for key in pins):
                    raise ScenarioRulesError("upgrade_transition_scenario_not_active")
                release_fields.update(releases.authorize_transition(config, providers, target, scenario=record))
                releases.require_source_migration_history(config, providers)
            if is_upgrade:
                _bind_upgrade_context(config, record, value, providers, target, resume=resume)
            providers.update({
                **resume,
                **release_fields,
                "target_version": target,
                "scenario_catalog": str(stage.name) + "/standalone-manifest.json",
                "patch_catalog": str(patch_catalog) if patch_catalog is not None else None,
                "zip_artifact_catalog": str(zip_catalog) if zip_catalog is not None else None,
                "scenario_cache": None,
                "patch_cache": None,
                "zip_artifact_cache": None,
                "run_id": str(value.get("run_id") or job.get("job_id") or job.get("command_id") or "scenario"),
                "config_file": str(getattr(config, "config_file_path", "")),
            })
            if "patch_catalog_url" in fields:
                from mcd_agent.mautic_patch_public_catalog import catalog_url
                providers["patch_catalog_url"] = catalog_url(config)
            from mcd_agent.mautic_upgrade_runtime import admission
            guard = admission(config, value["instance_uid"], providers["run_id"]) if is_upgrade else nullcontext(maintenance)
            with guard as maintenance:
                if resume:
                    if resume_context(config, str(value["instance_uid"]), value["resume_from_run"], providers, requested_target) != resume:
                        raise ScenarioRulesError("upgrade_resume_source_binding_invalid")
                result = launch(
                    rules=record["rules"], entrypoint=entrypoint, command_inputs=value,
                    providers={"selected_instance": providers, "published_scenario_closure": providers,
                               "runtime": providers, "target_resolver": {"latest_compatible_target": target}},
                    runner=ExternalProcessPolicy([], timeout_sec=int(getattr(config, "command_timeout_sec", 1800) or 1800)),
                    cwd=str(providers["application_root"]) if uses_target else str(stage.name),
                )
            envelope = {"status": result.get("status"),
                    "scenario": {"id": record["scenario_id"], "revision": record["scenario_revision"]},
                    **({"requested_target": requested_target or None, "resolved_target": target} if uses_target else {}),
                    "terminal_receipt": result.get("terminal_receipt"), "runner": result.get("runner")}
            if result.get("reason"):
                envelope["reason"] = result["reason"]
            if isinstance(result.get("runner_evidence"), Mapping):
                envelope["runner_evidence"] = dict(result["runner_evidence"])
            if maintenance:
                envelope["maintenance"] = maintenance
                if maintenance.get("admission_restored") is not True:
                    envelope.update(status="failed", reason="upgrade_admission_restore_pending")
            return envelope
        finally:
            stage.cleanup()
    except RunnerExecutionError as exc:
        result = getattr(exc, "terminal_receipt", getattr(exc, "result", None))
        return {"status": "failed", "reason": str(getattr(exc, "code", "scenario_runner_failed"))[:128], "terminal_receipt": dict(result) if isinstance(result, Mapping) else None, "runner_evidence": dict(getattr(exc, "evidence", {}) or {}), **({"maintenance": maintenance} if maintenance else {})}
    except RunnerTimeoutError as exc:
        return {"status": "failed", "reason": str(getattr(exc, "code", "scenario_runner_timeout"))[:128], "runner_evidence": dict(getattr(exc, "evidence", {}) or {}), **({"maintenance": maintenance} if maintenance else {})}
    except releases.TransitionDenied as exc:
        return {"status": "failed", "reason": exc.code, "upgrade_transition": exc.details}
    except (ScenarioRulesError, OSError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
        return {"status": "failed", "reason": getattr(exc, "code", "scenario_command_context_failed"),
                **({"maintenance": getattr(exc,"evidence")} if isinstance(getattr(exc,"evidence",None),dict) else {})}
