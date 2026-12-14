"""Selected upgrade facts in the existing MCD operation journal and inventory."""
from __future__ import annotations

import hashlib
import json
import re
import time
from contextlib import contextmanager

from mcd_agent.state_db import connect_state_db

_INSTANCE_DRAIN_TIMEOUT_SEC = 30


def operation_key(run_id):
    # Reuse the already deployed command intent identity and runtime_sync table.
    return "scenario_command:" + hashlib.sha256(json.dumps(
        ["mautic-upgrade", run_id], separators=(",", ":")).encode()).hexdigest()


def resume_context(config, instance_uid, previous_run, providers, requested_target):
    """Admit finishing an installed target after a recorded source-only success.

    The old operation remains immutable and is never replayed. This deliberately
    supports the first post-Composer checkpoint only; a partial patch or later
    lifecycle failure is not inferred safe from a version number.
    """
    from mcd_agent.instance_uid import canonical_instance_uid
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", str(previous_run or "")):
        raise UpgradeAdmissionError("upgrade_resume_run_invalid")
    target = requested_target or providers.get("source_version")
    if (not isinstance(target, str) or not re.fullmatch(r"\d+\.\d+\.\d+", target)
            or providers.get("source_version") != target or providers.get("install_type") != "composer"):
        raise UpgradeAdmissionError("upgrade_resume_cached_target_mismatch")
    conn = connect_state_db(config.state_db_path)
    try:
        row = conn.execute("SELECT payload_json FROM runtime_sync WHERE key=?", (operation_key(previous_run),)).fetchone()
        old = json.loads(row[0]) if row else {}
    finally:
        conn.close()
    if not isinstance(old, dict) or not isinstance(old.get("result"), dict):
        raise UpgradeAdmissionError("upgrade_resume_previous_operation_invalid")
    result = old["result"]
    terminal = result.get("terminal_receipt") or {}
    maintenance = result.get("maintenance") or {}
    if not isinstance(terminal, dict) or not isinstance(maintenance, dict):
        raise UpgradeAdmissionError("upgrade_resume_previous_operation_invalid")
    uid = canonical_instance_uid(instance_uid)
    if (old.get("phase") != "terminal" or old.get("operation_id") != previous_run
            or canonical_instance_uid(old.get("instance_uid", "")) != uid
            or result.get("status") != "failed" or terminal.get("status") != "failed"
            or terminal.get("schema") != "mcd-self-hosted-terminal-receipt-v2"
            or terminal.get("run_id") != previous_run or canonical_instance_uid(terminal.get("instance_uid", "")) != uid
            or terminal.get("failed_stage") != "catalog_after_source"
            or terminal.get("error_code") != "mcd_domain_operation_failed"
            or maintenance.get("admission_restored") is not True
            or canonical_instance_uid(maintenance.get("instance_uid", "")) != uid
            or maintenance.get("run_id") != previous_run):
        raise UpgradeAdmissionError("upgrade_resume_previous_operation_invalid")
    steps = terminal.get("steps")
    if not isinstance(steps, list) or len(steps) != 1 or not isinstance(steps[0], dict) or steps[0].get("id") != "composer_update":
        raise UpgradeAdmissionError("upgrade_resume_source_not_complete")
    source = steps[0].get("result") or {}
    from pathlib import Path
    expected_backup = str(Path(providers["project_root"]) / ".mcd" / "upgrade" / previous_run)
    if (not isinstance(source, dict) or not isinstance(source.get("backup"), dict)
            or type(source.get("exit_code")) is not int or source["exit_code"] != 0
            or source["backup"].get("directory") != expected_backup):
        raise UpgradeAdmissionError("upgrade_resume_source_binding_invalid")
    context = old.get("upgrade_context")
    if context is not None and (not isinstance(context, dict) or context.get("target_version") != target
            or context.get("root") != providers.get("application_root")
            or context.get("project_root") != providers.get("project_root")):
        raise UpgradeAdmissionError("upgrade_resume_source_binding_invalid")
    # The first checkpoint's existing receipt binds the target and confirms no
    # patch outcome. An engine write intent would mean possible partial source
    # work and is deliberately outside this narrow completion path.
    directory = Path(providers["mautic_application_root"]) / ".mcd" / "patch-plan-v3"
    phase_path = directory / (previous_run + ".post_source_install.evidence.json")
    if (phase_path.resolve() != phase_path or not phase_path.is_file()
            or phase_path.stat().st_size > 65536):
        raise UpgradeAdmissionError("upgrade_resume_phase_evidence_unavailable")
    phase_raw = phase_path.read_bytes()
    phase = json.loads(phase_raw)
    if (not isinstance(phase, dict) or phase.get("schema") != "mcd-mautic-patch-operation-v1"
            or phase.get("status") != "error" or phase.get("operation") != "apply"
            or phase.get("phase") != "post_source_install" or phase.get("run_id") != previous_run
            or canonical_instance_uid(phase.get("instance_uid", "")) != uid
            or phase.get("target_version") != target or phase.get("records") != []
            or not isinstance(phase.get("selected"), list) or not phase["selected"]
            or any(not isinstance(item, str) or not re.fullmatch(r"[A-Z0-9][A-Z0-9-]{2,95}", item) for item in phase["selected"])
            or len(set(phase["selected"])) != len(phase["selected"])):
        raise UpgradeAdmissionError("upgrade_resume_phase_evidence_invalid")
    engine_run = hashlib.sha256(json.dumps([previous_run, "post_source_install", phase["selected"]], separators=(",", ":")).encode()).hexdigest()
    if (directory / (engine_run + ".post_source_install.json")).exists():
        raise UpgradeAdmissionError("upgrade_resume_patch_intent_exists")
    original = phase.get("source_version")
    if (not isinstance(original, str) or not re.fullmatch(r"\d+\.\d+\.\d+", original)
            or tuple(map(int, original.split("."))) >= tuple(map(int, target.split(".")))
            or context is not None and context.get("source_version") != original):
        raise UpgradeAdmissionError("upgrade_resume_source_version_unproven")
    return {"resume_from_run": previous_run, "resume_after_stage": "composer_update",
            "resume_source_version": original, "target_version": target}


def active_context(config, instance_uid, run_id):
    from mcd_agent.instance_uid import canonical_instance_uid
    conn = connect_state_db(config.state_db_path)
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='runtime_sync'").fetchone():
            return None
        row = conn.execute("SELECT payload_json FROM runtime_sync WHERE key=?", (operation_key(run_id),)).fetchone()
        value = json.loads(row[0]) if row else {}
        from mcd_agent.update_admission import _pid_is_alive, _pid_start_time
        pid, start = value.get("executor_pid"), value.get("pid_start_time")
        live = (type(pid) is int and type(start) is int and start > 0
                and _pid_is_alive(pid) and _pid_start_time(pid) == start)
        if (value.get("phase") == "started" and canonical_instance_uid(value.get("instance_uid", "")) == canonical_instance_uid(instance_uid)
                and value.get("operation_id") == run_id and live):
            return value.get("upgrade_context")
        return None
    finally:
        conn.close()


class UpgradeAdmissionError(ValueError):
    def __init__(self, code, evidence=None):
        super().__init__(code)
        self.code, self.evidence = code, evidence or {}


def cached_applicability(config, instance_uid):
    """Use the dispatch predicate for normal cached availability, never a probe."""
    import sqlite3
    from mcd_agent.operation_support_providers import scenario_operations
    from mcd_agent.scenario_context import provide, required_provider_fields
    from mcd_agent.scenario_command_runtime import _check_applicability
    try:
        records = [row for row in scenario_operations(config)
                   if row["rules"]["module"].get("id") == "mautic-upgrade"
                   and row["rules"]["module"].get("capability") == "apply"]
        if len(records) != 1:
            return False
        rules = records[0]["rules"]
        providers = provide(config, instance_uid, required_fields=required_provider_fields(rules))
        _check_applicability(rules, providers)
        return True
    except (OSError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error):
        return False


def owns_admission(config, root, run_id):
    """The job ID joins an existing exact operation; it is not a bypass flag."""
    from mcd_agent.mautic_local_context import load_cached_install
    from mcd_agent.maintenance_mode import _read_instance_maintenance
    if not isinstance(run_id,str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", run_id):
        return False
    if not getattr(config,"scheduler_pause_flag_path",None):
        return False
    install = load_cached_install(config, root=root)
    active = active_context(config, install.instance_uid, run_id)
    marker = _read_instance_maintenance(config, root)
    domain = str(install.primary_domain or (install.domains or [""])[0]).lower().rstrip(".")
    return bool(active and active.get("root") == root and marker.get("active") is True
                and marker.get("domain") == domain
                and marker.get("operation_id") == run_id and marker.get("instance_uid") == install.instance_uid)


@contextmanager
def admission(config, instance_uid, run_id):
    from mcd_agent.mautic_local_context import load_cached_install
    from mcd_agent.maintenance_mode import instance_maintenance, focused_running_observation, InstanceMaintenanceError
    from mcd_agent.source_operation import source_operation_lease
    if not getattr(config,"scheduler_pause_flag_path",None):
        raise UpgradeAdmissionError("upgrade_admission_namespace_unavailable")
    install = load_cached_install(config, instance_uid=instance_uid)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", str(run_id or "")):
        raise UpgradeAdmissionError("upgrade_run_id_invalid")
    active = active_context(config, install.instance_uid, run_id)
    if active is None or active.get("root") != install.root:
        raise UpgradeAdmissionError("upgrade_execution_intent_not_active")
    evidence = {"scope": "instance", "instance_uid": instance_uid, "run_id": run_id,
                "neighbors_affected": False, "cron_stopped": False, "processes_killed": False}
    owned = False
    with source_operation_lease(config):
        try:
            before = instance_maintenance(config, install, action="status")
            if before["active"]:
                raise UpgradeAdmissionError("upgrade_instance_maintenance_already_active", evidence)
            enabled = instance_maintenance(config, install, action="on", operation_id=run_id,
                                           exclusive_wait_sec=5)
            if not enabled["changed"]:
                raise UpgradeAdmissionError("upgrade_instance_admission_not_owned", evidence)
            owned = True
            deadline = time.monotonic() + _INSTANCE_DRAIN_TIMEOUT_SEC
            attempts = 0
            while True:
                if not owns_admission(config, install.root, run_id):
                    raise UpgradeAdmissionError("upgrade_instance_admission_not_owned", evidence)
                observation = focused_running_observation(config, install.root)
                attempts += 1
                evidence.update(admission="blocked", drain_attempts=attempts,
                                drain_timed_out=False, **observation)
                if not observation["running_observation_complete"]:
                    raise UpgradeAdmissionError("upgrade_instance_not_drained", evidence)
                if observation["drained"]:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    evidence["drain_timed_out"] = True
                    raise UpgradeAdmissionError("upgrade_instance_not_drained", evidence)
                time.sleep(min(0.2, remaining))
            yield evidence
        except InstanceMaintenanceError as exc:
            raise UpgradeAdmissionError(str(exc), evidence) from exc
        finally:
            if owned:
                try:
                    off = instance_maintenance(config, install, action="off", expected_operation_id=run_id,
                                               exclusive_wait_sec=5)
                    evidence["admission_restored"] = off["active"] is False
                except (OSError, InstanceMaintenanceError) as exc:
                    evidence.update(admission_restored=False, restore_error=type(exc).__name__)


def reconcile_selected(config, instance_uid, operation_id):
    """Ordinary selected version/plugin/patch observation followed by state push."""
    from mcd_agent.inventory import InstanceInventory
    from mcd_agent.mautic_local_context import load_cached_install
    from mcd_agent.mautic_version_cache import refresh_mautic_version_cache
    from mcd_agent.state_push import sync_plugin_inventory_after_operation
    install = load_cached_install(config, instance_uid=instance_uid)
    version = refresh_mautic_version_cache([install], install.runtime_php_bin or config.php_bin,
        run_as_user=install.runtime_user or config.mautic_run_as_user)
    # Same normal inventory population helper; retain the exact identity/runtime.
    with InstanceInventory(config.state_db_path) as inventory:
        with inventory.conn:
            inventory._upsert_install(install, source=install.source)
    plugins = sync_plugin_inventory_after_operation(config, install,
        operation_id=operation_id, action="upgrade")
    return dict(status="ok" if version.get("status") == "ok" and version.get("updated") == 1 and plugins.get("status") == "ok" else "pending",
        version_cache=version, plugin_inventory=plugins)
