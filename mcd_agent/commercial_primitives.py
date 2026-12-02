"""Small, typed generic primitives exposed by the Portal worker.

This module deliberately contains no shell or caller supplied command line.
Only native observations and an empty-input inventory rescan are exposed here.
A mutating archive install is not advertised until it has its own typed,
artifact-bound contract.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

from mcd_agent.commercial_detector import (
    PORTAL_LOCAL_FACTS_CAPABILITIES,
    read_normalized_local_facts,
)
from mcd_agent.commercial_generic import capability_inventory_digest
from mcd_agent.install_readiness import collect_mautic_install_readiness
from mcd_agent.config import AgentConfig
from mcd_agent.hardware_profile import read_memory_kib
from mcd_agent.maintenance_mode import collect_maintenance_state
from mcd_agent.upgrade_os_external import upgrade_os_binding_identity


CAPABILITY_VERSION = "1.0"
COMMAND_VERSION = "1.0"
_SNAPSHOT_HASH_RE = re.compile(r"sha256:[0-9a-f]{64}")

_COMMANDS = (
    ("external_operation_cache", "sync_binding", True, "portal://mcd/input/external-operation-cache-sync-v1", "host"),
    ("host_facts", "read_host_facts", False, "portal://mcd/input/host-facts-v1", "host"),
    ("prerequisites", "check_prerequisites", False, "portal://mcd/input/prerequisites-v1", "host"),
    ("web_php", "check_web_php", False, "portal://mcd/input/web-php-v1", "host"),
    ("mysql", "check_mysql", False, "portal://mcd/input/mysql-v1", "host"),
    ("redis", "check_redis", False, "portal://mcd/input/redis-v1", "host"),
    ("inventory", "rescan_inventory", True, "portal://mcd/input/inventory-rescan-v1", "host"),
)


def _upgrade_os_binding(config: AgentConfig | None) -> dict[str, str] | None:
    if config is None:
        return None
    try:
        binding = upgrade_os_binding_identity(config)
    except RuntimeError:
        return None
    if (
        not isinstance(binding, Mapping)
        or set(binding) != {"binding_schema", "binding_sha256"}
        or binding.get("binding_schema") != "mcd-upgrade-os-binding-v1"
        or re.fullmatch(r"sha256:[0-9a-f]{64}", str(binding.get("binding_sha256") or "")) is None
    ):
        return None
    return {"binding_schema": str(binding["binding_schema"]), "binding_sha256": str(binding["binding_sha256"])}


def build_capability_inventory(
    *, installation_id: str, dns_name: str, config: AgentConfig | None = None,
) -> dict[str, Any]:
    """Build the exact secret-free inventory sent to Portal."""
    unsigned: dict[str, Any] = {
        "schema": "portal-mcd-capability-inventory-v1",
        "contract_version": "1.0",
        "request_id": f"capability-{installation_id}-{int(datetime.now(timezone.utc).timestamp() * 1000)}",
        "installation": {"installation_id": str(installation_id), "dns_name": str(dns_name).strip().lower()},
        "observed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "capabilities": [
            {
                "capability_id": capability_id,
                "version": CAPABILITY_VERSION,
                "commands": [
                    {
                        "command_id": command_id,
                        "version": COMMAND_VERSION,
                        "execution": "generic_primitive",
                        "mutates_state": mutates_state,
                        "input_schema_ref": schema_ref,
                        "target_scope": target_scope,
                    }
                ],
            }
            for capability_id, command_id, mutates_state, schema_ref, target_scope in sorted(_COMMANDS)
        ],
    }
    if config is not None:
        binding = _upgrade_os_binding(config)
        if binding is not None:
            unsigned["capabilities"].append(
                {
                    "capability_id": "maintenance",
                    "version": CAPABILITY_VERSION,
                    "commands": [
                        {
                            "command_id": "read_service_status",
                            "version": COMMAND_VERSION,
                            "execution": "generic_primitive",
                            "mutates_state": False,
                            "input_schema_ref": "portal://mcd/input/maintenance-service-status-v1",
                            "target_scope": "host",
                            **binding,
                        }
                    ],
                }
            )
        from mcd_agent.scenario_rules import capability_id, command_identity, load_local_command_rules
        for record in load_local_command_rules(config):
            rules = record["rules"]
            tokens = command_identity(rules)
            capability = {
                "capability_id": capability_id(rules),
                "version": CAPABILITY_VERSION,
                "commands": [
                    {
                        "command_id": tokens[-1],
                        "version": COMMAND_VERSION,
                        "execution": "generic_scenario",
                        "mutates_state": True,
                        "input_schema_ref": "portal://mcd/input/rules/" + record["scenario_id"] + "/" + record["scenario_revision"],
                        "target_scope": "instance",
                        **(binding or {}),
                    }
                ],
            }
            unsigned["capabilities"].append(capability)
        from mcd_agent.connected_host_lifecycle import capability as lifecycle_capability
        lifecycle = lifecycle_capability(config)
        if lifecycle is not None:
            unsigned["capabilities"].append(lifecycle)
        from mcd_agent.connected_host_source_export import capability as source_export_capability
        source_export = source_export_capability(config)
        if source_export is not None:
            unsigned["capabilities"].append(source_export)
        from mcd_agent.connected_host_prerequisites import capability as host_prerequisites_capability
        host_prerequisites = host_prerequisites_capability(config)
        if host_prerequisites is not None:
            unsigned["capabilities"].append(host_prerequisites)
        unsigned["capabilities"].sort(key=lambda item: str(item["capability_id"]))
    unsigned["inventory_sha256"] = capability_inventory_digest(unsigned)
    return unsigned


def _execute_maintenance_service_status(
    job: Mapping[str, Any], config: AgentConfig | None,
) -> Mapping[str, Any]:
    value = job.get("input")
    command = job.get("command")
    if (
        config is None
        or not isinstance(value, Mapping)
        or set(value) != {"action"}
        or value.get("action") != "status"
        or not isinstance(command, Mapping)
    ):
        return {"status": "failed", "reason": "commercial_maintenance_status_input_invalid"}
    binding = _upgrade_os_binding(config)
    if binding is None:
        return {"status": "failed", "reason": "commercial_maintenance_status_binding_unavailable"}
    advertised_binding = {
        "binding_schema": command.get("binding_schema"),
        "binding_sha256": command.get("binding_sha256"),
    }
    if advertised_binding != binding:
        return {"status": "failed", "reason": "commercial_maintenance_status_binding_mismatch"}
    try:
        maintenance = collect_maintenance_state(config)
    except Exception:
        return {"status": "failed", "reason": "commercial_maintenance_status_observation_failed"}
    external = maintenance.get("external_receipt") if isinstance(maintenance, Mapping) else None
    if (
        not isinstance(external, Mapping)
        or external.get("component") != "service"
        or external.get("action") != "status"
        or external.get("mutation_started") is not False
        or str(external.get("status") or "").strip().lower() not in {
            "already_present", "applied", "noop", "ok", "planned",
            "rolled_back", "success",
        }
    ):
        return {"status": "failed", "reason": "commercial_maintenance_status_receipt_invalid"}
    public_maintenance = {
        key: maintenance.get(key)
        for key in (
            "mode", "paused", "active", "cron_stopped", "cron_service_name",
            "cron_service_active", "cron_marker_present", "checked_at_utc",
        )
    }
    return {
        "status": "succeeded",
        "action": "status",
        "binding": {"schema": binding["binding_schema"], "sha256": binding["binding_sha256"]},
        "maintenance": public_maintenance,
        "external_receipt": dict(external),
    }


def _service_state(names: tuple[str, ...]) -> dict[str, Any]:
    for name in names:
        path = shutil.which("systemctl")
        if not path:
            return {"installed": False, "active": False, "service": "", "reason": "systemctl_unavailable"}
        try:
            proc = subprocess.run([path, "is-active", name], capture_output=True, text=True, timeout=5, check=False)
        except (OSError, subprocess.SubprocessError):
            continue
        if proc.returncode == 0 and (proc.stdout or "").strip() == "active":
            return {"installed": True, "active": True, "service": name}
        try:
            show = subprocess.run([path, "is-enabled", name], capture_output=True, text=True, timeout=5, check=False)
            if show.returncode == 0:
                return {"installed": True, "active": False, "service": name}
        except (OSError, subprocess.SubprocessError):
            pass
    return {"installed": False, "active": False, "service": ""}


def execute_generic_primitive(
    job: Mapping[str, Any], *, inventory_rescan: Callable[[], Any] | None = None,
    config: AgentConfig | None = None,
    scenario_downloader: Callable[[Mapping[str, Any]], bytes] | None = None,
    scenario_resolver: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
) -> Mapping[str, Any]:
    """Execute one declared primitive without caller-controlled paths or argv.

    Generic primitives reject caller-controlled paths, commands and secrets.
    The Mautic upgrade scenario is the one typed exception: its input carries
    only the target instance UID; MCD resolves every upgrade parameter and
    artifact itself.
    """
    command = str((job.get("command") or {}).get("command_id") or "")
    capability = str((job.get("capability") or {}).get("capability_id") or "")
    if command == "read_service_status" and capability == "maintenance":
        return _execute_maintenance_service_status(job, config)
    if config is not None:
        from mcd_agent.scenario_command_runtime import execute as execute_scenario_command
        from mcd_agent.scenario_rules import capability_id, command_identity, load_local_command_rules
        requested_capability = str((job.get("capability") or {}).get("capability_id") or "")
        for record in load_local_command_rules(config):
            rules = record["rules"]
            tokens = command_identity(rules)
            if requested_capability == capability_id(rules) and command == tokens[-1]:
                result = execute_scenario_command(
                    job,
                    config=config,
                    scenario_downloader=scenario_downloader,
                    scenario_resolver=scenario_resolver,
                    inventory_rescan=inventory_rescan,
                )
                if result.get("status") == "succeeded":
                    from mcd_agent.state_push import sync_patch_inventory_after_operation

                    value = job.get("input") if isinstance(job.get("input"), Mapping) else {}
                    sync_patch_inventory_after_operation(
                        config,
                        reason="mautic-upgrade-scenario",
                        instance_uid=str(value.get("instance_uid") or ""),
                    )
                return result
    value = job.get("input")
    capability_id = str((job.get("capability") or {}).get("capability_id") or "")
    if capability_id == "mautic_lifecycle":
        if config is None:
            return {"status": "failed", "reason": "mautic_lifecycle_config_unavailable"}
        from mcd_agent.connected_host_lifecycle import execute
        return execute(job, config=config)
    if capability_id == "mautic_source_export":
        if config is None:
            return {"status": "failed", "reason": "mautic_source_export_config_unavailable"}
        from mcd_agent.connected_host_source_export import execute
        return execute(job, config=config)
    if capability_id == "mautic_host_prerequisites":
        if config is None:
            return {"status": "failed", "reason": "mautic_host_prerequisites_config_unavailable"}
        from mcd_agent.connected_host_prerequisites import execute
        return execute(job, config=config)
    if capability_id == "external_operation_cache" and command == "sync_binding":
        if config is None:
            return {"status": "failed", "reason": "external_operation_cache_config_unavailable"}
        from mcd_agent.external_operation_cache import sync_binding
        return sync_binding(job, config=config)
    if not isinstance(value, Mapping) or value:
        return {"status": "failed", "reason": "commercial_generic_input_must_be_empty"}
    if command == "rescan_inventory":
        if inventory_rescan is None:
            return {"status": "failed", "reason": "commercial_inventory_rescan_unavailable"}
        try:
            outcome = inventory_rescan()
        except Exception:
            # Discovery may inspect protected local configuration. Never put
            # an exception containing that material into a command receipt.
            return {"status": "failed", "reason": "commercial_inventory_rescan_failed"}
        reference = None
        if isinstance(outcome, Mapping):
            count = outcome.get("discovered_count")
            reference = outcome.get("snapshot_reference")
        else:
            count = outcome
        if type(count) is not int or count < 0:
            return {"status": "failed", "reason": "commercial_inventory_rescan_result_invalid"}
        result: dict[str, Any] = {"status": "succeeded", "discovered_count": count}
        if reference is not None:
            if not isinstance(reference, Mapping):
                return {"status": "failed", "reason": "commercial_inventory_snapshot_reference_invalid"}
            raw_revision = reference.get("snapshot_revision")
            durable_hash = reference.get("durable_hash")
            if type(raw_revision) is not int or raw_revision < 0 or not isinstance(durable_hash, str) or _SNAPSHOT_HASH_RE.fullmatch(durable_hash) is None:
                return {"status": "failed", "reason": "commercial_inventory_snapshot_reference_invalid"}
            result["snapshot_reference"] = {"snapshot_revision": raw_revision, "durable_hash": durable_hash}
        return result
    if command == "read_host_facts":
        try:
            cpu_count = os.cpu_count()
        except OSError:
            cpu_count = None
        memory_kib = read_memory_kib()
        return {
            "status": "succeeded",
            "facts": read_normalized_local_facts(capabilities=list(PORTAL_LOCAL_FACTS_CAPABILITIES)),
            "hardware_observation": {
                "cpu_count": cpu_count if type(cpu_count) is int and cpu_count > 0 else None,
                "memory_kib": memory_kib if type(memory_kib) is int and memory_kib > 0 else None,
            },
        }
    readiness = collect_mautic_install_readiness(config)
    if command == "check_prerequisites":
        return {"status": "succeeded", "readiness": readiness}
    if command == "check_web_php":
        return {"status": "succeeded", "web": readiness.get("nginx", {}), "php": readiness.get("php", {})}
    if command == "check_mysql":
        return {"status": "succeeded", "database": readiness.get("database", {})}
    if command == "check_redis":
        return {"status": "succeeded", "redis": _service_state(("redis-server", "redis"))}
    return {"status": "failed", "reason": "commercial_generic_command_not_implemented"}

