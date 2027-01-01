"""Registered delivery of pinned instance scenarios through the existing TaskStore."""

from __future__ import annotations

import argparse
from contextlib import ExitStack, closing
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import tempfile
from urllib.parse import urlsplit
from urllib import request

from mcd_agent.api_mautic_queue import request_key
from mcd_agent.apt_jobs import host_task_root, validate_operation_id
from mcd_agent.mautic_local_context import cached_local_context, load_cached_install
from mcd_agent.enrollment import _NoRedirect
from mcd_agent.mcc_transport import mcc_request
from mcd_agent.maintenance_mode import InstanceMaintenanceError, focused_running_observation, instance_dispatch_fence
from mcd_agent.scenario_rules import capability_id, command_identity, load_local_command_rules
from mcd_agent.scenario_sync import COMPOSER_SCENARIO
from mcd_agent.source_operation import source_operation_lease
from mcd_mautic_queue_provider.state import HybridTaskStore
from mcd_scheduler_core.model import COMMAND_SEPARATOR

UPGRADE = "mautic-upgrade"
DELETE_PLAN = "instance-delete-plan"
DELETE = "instance-delete"
COMPOSER = "composer-move"
COMPOSER_PHP_CAPABILITY = "registered-composer-move-php-v1"
COMPOSER_RECEIPT_SCHEMA = "mcc-mautic-composer-move-terminal-receipt-v1"
_COMPOSER_INPUTS = {"instance_uid", "run_id", "expected_root", "expected_domain",
                    "target_version", "php_minor", "skeleton_archive", "skeleton_sha256", "skeleton_size_bytes"}
TASK_TYPE = "registered_instance_scenario"
CAPABILITIES = {
    UPGRADE: "registered-mautic-upgrade-v1",
    COMPOSER: "registered-composer-move-v1",
    DELETE_PLAN: "registered-instance-delete-plan-v1",
    DELETE: "registered-instance-delete-v1",
}
_PLACEMENT = {"expected_root", "expected_domain"}
_COMPOSER_PINS = {"target_version", "php_minor", "skeleton_sha256", "skeleton_size_bytes"}
_BINDING = _PLACEMENT | {"scenario_catalog_sha256"}
_DELETE_FLAGS = {"delete_files", "delete_vhost", "delete_db"}
_DELETE_BACKUP = {"backup_contract_sha256", "backup_profile_sha256", "backup_enabled", "backup_required"}
FIELDS = {
    UPGRADE: _BINDING | {"target_version"},
    COMPOSER: _BINDING | _COMPOSER_PINS | {"confirm"},
    DELETE_PLAN: _BINDING | _DELETE_FLAGS | _DELETE_BACKUP,
    DELETE: _BINDING | _DELETE_FLAGS | _DELETE_BACKUP | {"plan_operation_id", "delete_plan_sha256", "confirm"},
}
_SHA = re.compile(r"[0-9a-f]{64}")
_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
_REASON = re.compile(r"[a-z0-9_]{1,96}")


def _forwards_input(rules, field: str) -> bool:
    translation = rules["argv_translation"]
    return (rules["context"]["bindings"].get(field) == f"command.inputs.{field}"
            and any(row["from"] == f"context.{field}" for row in translation["required"] + translation["optional"]))


def _records(records, operation):
    if operation == UPGRADE:
        tokens = ("mautic-upgrade", "apply")
        required = {"instance_uid", "target", "run_id"}
    elif operation == COMPOSER:
        tokens = (COMPOSER_SCENARIO, "apply")
        required = _COMPOSER_INPUTS
    else:
        tokens = ("mautic-delete", "apply")
        required = {"instance_uid", "host_address", "run_id", "operation", "expected_root", "expected_domain"}
        required.update({"delete_resources", "backup_contract_sha256", "expected_delete_plan_sha256"})
    for record in records:
        rules = record["rules"]
        fields = rules["command"]["inputs"]
        if record["scenario_id"] != tokens[0] or rules["module"]["id"] != tokens[0]:
            continue
        if operation == COMPOSER and (
            rules.get("receipt", {}).get("schema") != COMPOSER_RECEIPT_SCHEMA
            or rules.get("execution") != {"replay_policy": "never", "operation_id": "command.inputs.run_id"}
            or {row["name"] for row in fields["required"]} != required or fields["optional"]
            or not all(_forwards_input(rules, key) for key in required)
        ):
            continue
        if operation in {DELETE, DELETE_PLAN} and not all(_forwards_input(rules, key) for key in (
                "expected_delete_plan_sha256", "delete_resources", "backup_contract_sha256")):
            continue
        if command_identity(rules) == tokens and required <= {
            row["name"] for row in fields["required"] + fields["optional"]
        }:
            yield record


def capabilities(cfg, registration) -> list[str]:
    operations = available_operations(cfg, registration)
    result = [CAPABILITIES[operation] for operation in operations]
    if COMPOSER in operations:
        result.append(COMPOSER_PHP_CAPABILITY)
    return result


def composer_move_preflight(install, version: str, *, nginx_files=None) -> dict:
    from mcd_agent.instance_runtime import composer_php_binding

    result = {"status": "unavailable", "root": install.root, "domain": install.primary_domain or "",
              "mautic_version": version or "", "php_minor": None, "reason": "composer_move_source_unsupported"}
    if install.install_type != "zip" or install.runtime != "host":
        return result
    if not isinstance(version, str) or not _VERSION.fullmatch(version):
        return {**result, "reason": "composer_move_source_version_unavailable"}
    try:
        version_php, _, _ = composer_php_binding(install, nginx_files=nginx_files)
    except ValueError as exc:
        return {**result, "reason": str(exc)}
    return {**result, "status": "observed", "php_minor": version_php, "reason": None}


def available_operations(cfg, registration) -> list[str]:
    if not registration:
        return []
    selected = load_local_command_rules(cfg)
    return [operation for operation in (UPGRADE, DELETE_PLAN, DELETE, COMPOSER)
            if (operation not in {UPGRADE, COMPOSER} or registration.get("catalog_credential"))
            and any(_records(selected, operation))]


def command(cfg, operation_id: str, generation: int) -> list[str]:
    return [sys.executable, "-m", "mcd_agent.api_instance_scenarios", "--config", cfg.config_file_path,
            "--operation-id", validate_operation_id(operation_id), "--registration-generation", str(generation)]


def _path(cfg, operation_id: str, kind: str) -> Path:
    key = sha256(validate_operation_id(operation_id).encode()).hexdigest()
    return Path(cfg.state_db_path).resolve().parent / "registered-instance-scenarios" / f"{key}.{kind}.json"


def _ensure_private_directory(path: Path) -> None:
    path.mkdir(mode=0o700, exist_ok=True)
    entry = path.lstat()
    if not stat.S_ISDIR(entry.st_mode) or entry.st_uid != os.geteuid() or stat.S_IMODE(entry.st_mode) != 0o700:
        raise ValueError("instance_scenario_directory_untrusted")


def _write(path: Path, value) -> None:
    _ensure_private_directory(path.parent)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".operation-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(value, file, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _read(path: Path) -> dict:
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
        mode = os.fstat(file.fileno())
        if not stat.S_ISREG(mode.st_mode) or mode.st_uid != os.geteuid() or stat.S_IMODE(mode.st_mode) != 0o600:
            raise ValueError("instance_scenario_record_untrusted")
        data = file.read(4 * 1024 * 1024 + 1)
    if len(data) > 4 * 1024 * 1024:
        raise ValueError("instance_scenario_record_invalid")
    value = json.loads(data)
    if not isinstance(value, dict):
        raise ValueError("instance_scenario_record_invalid")
    return value


def _validate_delete_resource_scope(value: dict, terminal: dict) -> None:
    plan = terminal.get("delete_plan")
    resources = [resource for resource in ("files", "vhost", "db") if value[f"delete_{resource}"]]
    allowed = {
        "files": value["delete_files"],
        "vhost": value["delete_vhost"],
        "certificates": value["delete_vhost"],
        "database": value["delete_db"],
        "database_user": value["delete_db"],
    }
    flags = plan.get("delete_flags") if isinstance(plan, dict) else None
    if (not isinstance(flags, dict) or set(flags) != set(allowed) or plan.get("delete_resources") != resources
            or any(type(enabled) is not bool or enabled and not allowed[key] for key, enabled in flags.items())):
        raise ValueError("instance_delete_plan_resource_scope_invalid")



def _check_input(cfg, receipt, value: dict):
    operation = receipt["operation"]
    fields = set(value)
    if operation == COMPOSER:
        pins = fields & _COMPOSER_PINS
        if fields - FIELDS[operation] or not (_PLACEMENT | {"confirm"}) <= fields or (pins and pins != _COMPOSER_PINS):
            raise ValueError("instance_scenario_input_invalid")
    elif fields != FIELDS[operation]:
        raise ValueError("instance_scenario_input_invalid")
    if validate_operation_id(receipt["run_id"]) != receipt["run_id"]:
        raise ValueError("instance_scenario_run_id_invalid")
    install = load_cached_install(cfg, instance_uid=receipt["instance_uid"])
    if (install.instance_uid != receipt["instance_uid"] or install.root != value["expected_root"]
            or install.primary_domain != value["expected_domain"] or not install.primary_domain):
        raise ValueError("instance_scenario_binding_changed")
    if operation == COMPOSER:
        if value["confirm"] is not True:
            raise ValueError("composer_move_binding_invalid")
        target = cached_local_context(install)["source_version"]
        preflight = composer_move_preflight(install, target)
        if preflight["status"] != "observed":
            raise ValueError(preflight["reason"])
        if pins:
            digest, size = value["skeleton_sha256"], value["skeleton_size_bytes"]
            if (value["target_version"] != target or not isinstance(digest, str) or not _SHA.fullmatch(digest)
                    or type(size) is not int or size <= 0):
                raise ValueError("composer_move_binding_invalid")
            if value["php_minor"] != preflight["php_minor"]:
                raise ValueError("composer_move_php_minor_mismatch")
    catalog = value.get("scenario_catalog_sha256", receipt.get("scenario_catalog_sha256"))
    if ("scenario_catalog_sha256" in value or catalog is not None) and (
            not isinstance(catalog, str) or not _SHA.fullmatch(catalog)):
        raise ValueError("instance_scenario_catalog_pin_invalid")
    if catalog is None and (operation != COMPOSER or receipt.get("input") is not None):
        raise ValueError("instance_scenario_catalog_pin_unavailable")
    selected = load_local_command_rules(cfg, **({"expected_catalog_sha256": catalog} if catalog else {}))
    choices = list(_records(selected, operation))
    if len(choices) != 1 or (catalog is not None and choices[0]["catalog_sha256"] != catalog):
        raise ValueError("instance_scenario_catalog_pin_unavailable")
    if operation == COMPOSER:
        return {**choices[0], "composer_source": {"target_version": target, "php_minor": preflight["php_minor"]}}
    if operation == UPGRADE:
        target = value["target_version"]
        if not isinstance(target, str) or not _VERSION.fullmatch(target):
            raise ValueError("instance_upgrade_input_invalid")
    else:
        if any(type(value[name]) is not bool for name in _DELETE_FLAGS) or not any(value[name] for name in _DELETE_FLAGS):
            raise ValueError("instance_delete_resources_invalid")
        backup_sha = value["backup_contract_sha256"]
        if (not isinstance(backup_sha, str) or not _SHA.fullmatch(backup_sha)
                or type(value["backup_enabled"]) is not bool or type(value["backup_required"]) is not bool
                or value["backup_required"] and not value["backup_enabled"]):
            raise ValueError("instance_delete_backup_policy_invalid")
        profile_sha = value["backup_profile_sha256"]
        if profile_sha is None:
            if value["backup_required"]:
                raise ValueError("instance_delete_backup_profile_pin_required")
        elif not value["backup_enabled"] or not isinstance(profile_sha, str) or not _SHA.fullmatch(profile_sha):
            raise ValueError("instance_delete_backup_policy_invalid")
    if operation == DELETE:
        if value["confirm"] is not True:
            raise ValueError("instance_delete_confirmation_required")
        plan_id = validate_operation_id(value.get("plan_operation_id", ""))
        if plan_id == receipt["operation_id"]:
            raise ValueError("instance_delete_plan_required")
        try:
            outcome = _read(_path(cfg, plan_id, "result"))
        except FileNotFoundError:
            raise ValueError("instance_delete_plan_required") from None
        if (outcome.get("status") != "succeeded" or outcome.get("operation") != DELETE_PLAN
                or outcome.get("instance_uid") != receipt["instance_uid"]
                or outcome.get("host_uid") != receipt["host_uid"]
                or outcome.get("generation") != receipt["generation"]
                or outcome.get("catalog_sha256") != catalog
                or outcome.get("expected_root") != install.root or outcome.get("expected_domain") != install.primary_domain
                or any(outcome.get(key) != value[key] for key in _DELETE_FLAGS | _DELETE_BACKUP)
                or not isinstance(value.get("delete_plan_sha256"), str) or not _SHA.fullmatch(value["delete_plan_sha256"])
                or outcome.get("delete_plan_sha256") != value["delete_plan_sha256"]):
            raise ValueError("instance_delete_plan_mismatch")
        _validate_delete_resource_scope(value, outcome.get("terminal_receipt") or {})
    return choices[0]


def _composer_archive_matches(artifact: Path, digest: str, size: int) -> bool:
    try:
        with os.fdopen(os.open(artifact, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
            entry = os.fstat(file.fileno())
            if not stat.S_ISREG(entry.st_mode) or entry.st_uid != os.geteuid() or entry.st_size != size:
                return False
            checksum = sha256()
            for chunk in iter(lambda: file.read(1024 * 1024), b""):
                checksum.update(chunk)
            return checksum.hexdigest() == digest
    except FileNotFoundError:
        return False


def _selected_skeleton(cfg, value, registration) -> tuple[Path, str, int]:
    origin = registration["mcc_origin"]
    parsed = urlsplit(origin)
    credential = registration.get("catalog_credential")
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.path or parsed.query or parsed.fragment or not credential):
        raise ValueError("composer_skeleton_registration_invalid")
    digest, size = value.get("skeleton_sha256"), value.get("skeleton_size_bytes")
    target, php_minor = value["target_version"], value["php_minor"]
    base = origin + f"/api/v1/agent/mautic-skeletons/{target}/{php_minor}"
    directory = Path(cfg.state_db_path).resolve().parent / "registered-composer-skeletons"
    _ensure_private_directory(directory)

    if digest is not None:
        artifact = directory / (digest + ".tar.gz")
        if _composer_archive_matches(artifact, digest, size):
            return artifact, digest, size
    headers = {"Authorization": f"Bearer {credential}"}
    opener = request.build_opener(_NoRedirect())
    with opener.open(mcc_request(base, headers=headers), timeout=15) as response:
        raw = response.read(2 * 1024 * 1024 + 1)
    if len(raw) > 2 * 1024 * 1024:
        raise ValueError("composer_skeleton_metadata_invalid")
    metadata = json.loads(raw)
    if not isinstance(metadata, dict) or not isinstance(metadata.get("artifact"), dict):
        raise ValueError("composer_skeleton_metadata_invalid")
    pin = metadata["artifact"]
    offered_digest, offered_size = pin.get("sha256"), pin.get("size_bytes")
    if not isinstance(offered_digest, str) or not _SHA.fullmatch(offered_digest) or type(offered_size) is not int or offered_size <= 0:
        raise ValueError("composer_skeleton_metadata_invalid")
    archive_url = f"{base}/artifact/{offered_digest}"
    if (metadata.get("component_kind") != "composer" or metadata.get("webroot") != "docroot"
            or metadata.get("ready") is not True or metadata.get("mautic_version") != target
            or metadata.get("build_php") != php_minor or metadata.get("runtime_php") != php_minor
            or metadata.get("runtime_match") != "exact_build_php_minor" or pin.get("download_url") != archive_url
            or digest is not None and (offered_digest != digest or offered_size != size)):
        raise ValueError("composer_skeleton_pin_mismatch")
    digest, size = offered_digest, offered_size
    artifact = directory / (digest + ".tar.gz")
    if _composer_archive_matches(artifact, digest, size):
        return artifact, digest, size
    fd, temporary = tempfile.mkstemp(dir=directory, prefix=".skeleton-")
    try:
        with os.fdopen(fd, "wb") as file, opener.open(mcc_request(archive_url, headers=headers), timeout=120) as response:
            checksum, size_read = sha256(), 0
            while chunk := response.read(min(1024 * 1024, size - size_read + 1)):
                size_read += len(chunk)
                if size_read > size:
                    raise ValueError("composer_skeleton_size_invalid")
                checksum.update(chunk)
                file.write(chunk)
            if size_read != size or checksum.hexdigest() != digest:
                raise ValueError("composer_skeleton_sha256_mismatch")
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, artifact)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return artifact, digest, size


def _prepare_job(cfg, receipt, value, registration) -> None:
    if (not registration or receipt["generation"] != registration["generation"]
            or receipt["host_uid"] != registration["host_uid"]):
        raise ValueError("instance_scenario_registration_changed")
    if receipt["operation"] in {UPGRADE, COMPOSER} and not registration.get("catalog_credential"):
        raise ValueError("instance_scenario_catalog_credential_unavailable")
    operation_id = receipt["operation_id"]
    path = _path(cfg, operation_id, "input")
    bound = {key: receipt[key] for key in ("operation_id", "operation", "run_id", "host_uid", "generation", "instance_uid")}
    job = {**bound, "input": value}
    prior = _read(path) if path.exists() else None
    if receipt["operation"] == COMPOSER:
        replay_pin = prior.get("scenario_catalog_sha256") if prior is not None else None
        if prior is not None and (not isinstance(replay_pin, str) or not _SHA.fullmatch(replay_pin)):
            raise ValueError("instance_scenario_catalog_pin_unavailable")
        record = _check_input(cfg, {**receipt, "scenario_catalog_sha256": replay_pin}, value)
        job["scenario_catalog_sha256"] = record["catalog_sha256"]
    else:
        _check_input(cfg, receipt, value)
    if prior is None:
        _write(path, job)
    elif prior != job:
        raise ValueError("instance_scenario_request_changed")


def enqueue(cfg, receipt, value, registration) -> None:
    _prepare_job(cfg, receipt, value, registration)
    operation_id = receipt["operation_id"]
    with closing(HybridTaskStore(cfg.state_db_path, cfg, migrate=False)) as store:
        store.enqueue_bound_request(
            root=host_task_root(cfg.state_db_path), task_type=TASK_TYPE, entity_id=None,
            command_str=COMMAND_SEPARATOR.join(command(cfg, operation_id, receipt["generation"])),
            timeout_sec=6 * 60 * 60, subject_id=receipt["instance_uid"], request_key=request_key(receipt),
        )


def run_local_composer(cfg, *, instance_uid=None, root=None, domain=None, major=None, confirm=False) -> dict:
    from uuid import uuid4

    from mcd_agent.api import registration_for_state

    if not confirm:
        raise ValueError("composer_move_confirmation_required")
    if bool(instance_uid) == bool(root):
        raise ValueError("instance_scenario_binding_changed")
    install = load_cached_install(cfg, instance_uid=instance_uid, root=root)
    if (root is not None and root != install.root or domain is not None and domain != install.primary_domain
            or major is not None and major != install.mautic_major or not install.instance_uid):
        raise ValueError("instance_scenario_binding_changed")
    registration = registration_for_state(cfg.state_db_path)
    if not registration:
        raise ValueError("instance_scenario_registration_changed")
    operation_id = str(uuid4())
    receipt = {"operation_id": operation_id, "run_id": operation_id, "operation": COMPOSER,
               "instance_uid": install.instance_uid, "host_uid": registration["host_uid"],
               "generation": registration["generation"]}
    _prepare_job(cfg, receipt, {"expected_root": install.root, "expected_domain": install.primary_domain,
                                "confirm": True}, registration)
    return execute(cfg, operation_id, registration["generation"], registration)



def result(cfg, receipt) -> dict | None:
    try:
        outcome = _read(_path(cfg, receipt["operation_id"], "result"))
    except (OSError, ValueError):
        return None
    if any(outcome.get(key) != receipt[key] for key in ("operation", "operation_id", "host_uid", "instance_uid", "generation")):
        return None
    return {key: outcome[key] for key in ("status", "reason", "scenario", "terminal_receipt", "reconciliation",
                                         "delete_plan_sha256", "composer_move", "predelete_backup",
                                         "current_version", "requested_target", "resolved_target")
            if key in outcome}


def _predelete_backup(cfg, root: str, profile_sha256: str) -> dict:
    from mcd_backup_provider.backup import backup_instance_run

    try:
        backup = backup_instance_run(cfg, root, expected_profile_sha256=profile_sha256)
    except ValueError as exc:
        reason = "predelete_backup_profile_changed" if str(exc) == "predelete_backup_profile_changed" else "predelete_backup_failed"
        return {"status": "failed", "error_code": reason}
    except (OSError, RuntimeError, sqlite3.Error):
        return {"status": "failed", "error_code": "predelete_backup_failed"}
    if not backup.ok or not backup.backup_id or not isinstance(backup.sha256, str) or not _SHA.fullmatch(backup.sha256):
        return {"status": "failed", "error_code": "predelete_backup_receipt_unavailable"}
    return {"status": "succeeded", "backup_id": backup.backup_id, "sha256": backup.sha256,
            "completed_at": backup.completed_at}


def _fence_mutation(guard: ExitStack, cfg, root: str) -> None:
    if not guard.enter_context(instance_dispatch_fence(cfg, root, exclusive=True, exclusive_wait_sec=5)):
        raise InstanceMaintenanceError("instance_scenario_admission_unavailable")
    running = focused_running_observation(cfg, root)
    if not running["running_observation_complete"]:
        raise InstanceMaintenanceError("instance_scenario_running_observation_unavailable")
    if not running["drained"]:
        raise InstanceMaintenanceError("instance_scenario_instance_busy")


def _reconcile_composer_placement(cfg, uid: str, domain: str, target_root: str) -> dict:
    from mcd_agent.inventory import InstanceInventory
    from mcd_agent.state_push import push_state_now

    try:
        with InstanceInventory(cfg.state_db_path) as inventory:
            inventory.rescan(cfg)
            if not any(install.instance_uid == uid and install.root == target_root
                       and install.primary_domain == domain and install.install_type == "composer"
                       for install in inventory.list_instances()):
                return {"status": "pending", "reason": "composer_move_target_inventory_pending"}
        ok, _message = push_state_now(cfg)
        if not ok:
            return {"status": "pending", "reason": "composer_move_state_delivery_pending"}
    except (OSError, RuntimeError, ValueError, sqlite3.Error):
        return {"status": "pending", "reason": "composer_move_target_reconciliation_pending"}
    return {"status": "ok"}



def execute(cfg, operation_id, generation, registration) -> dict:
    from mcd_agent.scenario_command_runtime import execute as run_scenario

    job = _read(_path(cfg, operation_id, "input"))
    try:
        prior = _read(_path(cfg, operation_id, "result"))
    except FileNotFoundError:
        pass
    else:
        if all(prior.get(key) == job[key] for key in ("operation_id", "operation", "host_uid", "instance_uid", "generation")):
            return prior
        raise ValueError("instance_scenario_result_binding_changed")
    value = job["input"]
    operation = job["operation"]
    outcome = {**{key: job[key] for key in ("operation", "operation_id", "host_uid", "instance_uid", "generation")},
               **{key: value[key] for key in ("expected_root", "expected_domain")},
               "catalog_sha256": value.get("scenario_catalog_sha256", job.get("scenario_catalog_sha256")),
               **{key: value[key] for key in _DELETE_FLAGS | _DELETE_BACKUP if key in value}}
    with source_operation_lease(cfg), ExitStack() as guard:
        try:
            if (not registration or generation != registration["generation"]
                    or job["generation"] != generation or job["host_uid"] != registration["host_uid"]
                    or job["operation_id"] != operation_id):
                raise ValueError("instance_scenario_registration_changed")
            record = _check_input(cfg, job, value)
            rules = record["rules"]
            selected = {"instance_uid": job["instance_uid"]}
            if operation == COMPOSER:
                from mcd_agent.api import registration_for_state

                source = record["composer_source"]
                archive, skeleton_sha256, skeleton_size = _selected_skeleton(cfg, {**value, **source}, registration)
                current = registration_for_state(cfg.state_db_path)
                if not current or any(current.get(key) != registration.get(key) for key in ("generation", "host_uid", "agent_id")):
                    raise ValueError("instance_scenario_registration_changed")
                _fence_mutation(guard, cfg, value["expected_root"])
                record = _check_input(cfg, job, value)
                if record["composer_source"] != source:
                    raise ValueError("composer_move_source_binding_changed")
                rules = record["rules"]
                selected.update(
                    run_id=job["run_id"], expected_root=value["expected_root"], expected_domain=value["expected_domain"],
                    **source, skeleton_archive=str(archive),
                    skeleton_sha256=skeleton_sha256, skeleton_size_bytes=str(skeleton_size),
                )
            elif operation == UPGRADE:
                selected.update(target=value["target_version"], run_id=job["run_id"])
            else:
                selected.update(host_address=urlsplit(registration["api_url"]).hostname, run_id=job["run_id"],
                                expected_root=value["expected_root"], expected_domain=value["expected_domain"],
                                operation="preflight" if operation == DELETE_PLAN else "apply")
                selected["backup_contract_sha256"] = value["backup_contract_sha256"]
                selected["delete_resources"] = ",".join(resource for resource in ("files", "vhost", "db")
                                                            if value[f"delete_{resource}"])
                if operation == DELETE:
                    _fence_mutation(guard, cfg, value["expected_root"])
                    _check_input(cfg, job, value)
                    selected["expected_delete_plan_sha256"] = value["delete_plan_sha256"]
                    if value["backup_enabled"]:
                        profile_pin = value["backup_profile_sha256"]
                        backup = (
                            _predelete_backup(cfg, value["expected_root"], profile_pin)
                            if profile_pin is not None
                            else {"status": "skipped", "error_code": "predelete_backup_profile_unavailable"}
                        )
                        outcome["predelete_backup"] = backup
                        if value["backup_required"] and backup["status"] != "succeeded":
                            outcome.update(status="blocked", reason=backup["error_code"])
                            _write(_path(cfg, operation_id, "result"), outcome)
                            return outcome
            response = run_scenario({
                "job_id": job["run_id"], "command": {"command_id": "apply"},
                "capability": {"capability_id": capability_id(rules)}, "input": selected,
                "scenario_catalog_sha256": record["catalog_sha256"],
            }, config=cfg)
            outcome["status"] = response["status"]
            terminal = response.get("terminal_receipt")
            if isinstance(terminal, dict):
                outcome["terminal_receipt"] = terminal
            if outcome["status"] == "succeeded":
                if not isinstance(terminal, dict) or terminal.get("status") != "succeeded":
                    raise ValueError("instance_scenario_terminal_receipt_missing")
                if operation == COMPOSER:
                    scope = {"instance_uid": job["instance_uid"], "root": value["expected_root"],
                             "domain": value["expected_domain"]}
                    target_root = terminal.get("target_root")
                    if (
                        terminal.get("schema") != COMPOSER_RECEIPT_SCHEMA or terminal.get("run_id") != job["run_id"]
                        or terminal.get("scope") != scope or type(terminal.get("exit_code")) is not int
                        or terminal["exit_code"] != 0
                        or terminal.get("source_retained") is not True or terminal.get("database_changed") is not False
                        or terminal.get("final_version") != selected["target_version"]
                        or terminal.get("php_minor") != selected["php_minor"]
                        or terminal.get("skeleton_sha256") != selected["skeleton_sha256"]
                        or not isinstance(target_root, str) or not Path(target_root).is_absolute()
                        or target_root == value["expected_root"] or ".." in Path(target_root).parts
                    ):
                        raise ValueError("composer_move_terminal_binding_invalid")
                    outcome["composer_move"] = {
                        "source_root": value["expected_root"], "target_root": target_root,
                        "skeleton_sha256": selected["skeleton_sha256"], "mautic_version": selected["target_version"],
                        "php_minor": selected["php_minor"],
                    }
                elif operation == UPGRADE:
                    if terminal.get("final_version") != value["target_version"]:
                        raise ValueError("instance_upgrade_final_version_mismatch")
                else:
                    expected_scope = {"instance_uid": job["instance_uid"], "root": value["expected_root"],
                                      "domain": value["expected_domain"], "host_address": selected["host_address"],
                                      "dns": "not_touched"}
                    scope = terminal.get("scope")
                    if (terminal.get("mode") != selected["operation"] or terminal.get("run_id") != job["run_id"]
                            or not isinstance(scope, dict)
                            or any(scope.get(key) != expected for key, expected in expected_scope.items())):
                        raise ValueError("instance_delete_terminal_binding_invalid")
                    digest = terminal.get("delete_plan_sha256")
                    if (not isinstance(digest, str) or not _SHA.fullmatch(digest)
                            or terminal.get("backup_contract_sha256") != value["backup_contract_sha256"]):
                        raise ValueError("instance_delete_terminal_binding_invalid")
                    if operation == DELETE_PLAN:
                        if terminal.get("mutation_started") is not False:
                            raise ValueError("instance_delete_preflight_invalid")
                        _validate_delete_resource_scope(value, terminal)
                        outcome["delete_plan_sha256"] = digest
                    elif digest != value["delete_plan_sha256"]:
                        raise ValueError("instance_delete_terminal_binding_invalid")
            if isinstance(response.get("scenario"), dict):
                outcome["scenario"] = response["scenario"]
            if isinstance(response.get("reconciliation"), dict):
                outcome["reconciliation"] = response["reconciliation"]
            if response["status"] == "no_update_available":
                outcome.update({name: response.get(name) for name in ("current_version", "requested_target", "resolved_target")})
            reason = terminal.get("error_code") if isinstance(terminal, dict) else None
            reason = reason or response.get("reason")
            if isinstance(reason, str) and _REASON.fullmatch(reason):
                outcome["reason"] = reason
            if outcome.get("composer_move"):
                # Persist the measured result before inventory/state work.
                outcome["reconciliation"] = {"status": "pending", "reason": "composer_move_target_reconciliation_pending"}
                _write(_path(cfg, operation_id, "result"), outcome)
                guard.close()
                outcome["reconciliation"] = _reconcile_composer_placement(
                    cfg, job["instance_uid"], value["expected_domain"], outcome["composer_move"]["target_root"],
                )
        except InstanceMaintenanceError as exc:
            reason = str(exc)
            outcome.update(status="blocked", reason=reason if _REASON.fullmatch(reason) else "instance_scenario_admission_blocked")
        except (OSError, KeyError, ValueError, RuntimeError) as exc:
            reason = str(exc)
            outcome.update(status="failed", reason=reason if _REASON.fullmatch(reason) else "instance_scenario_failed")
        _write(_path(cfg, operation_id, "result"), outcome)
    return outcome


def main() -> int:
    from mcd_agent.api import registration_for_state
    from mcd_agent.config import load_config

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    parser.add_argument("--operation-id", type=validate_operation_id, required=True)
    parser.add_argument("--registration-generation", type=int, required=True)
    args = parser.parse_args()
    cfg = load_config(args.config, allow_recover_from_mcc=False)
    outcome = execute(cfg, args.operation_id, args.registration_generation, registration_for_state(cfg.state_db_path))
    return 0 if outcome["status"] in {"succeeded", "no_update_available"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
