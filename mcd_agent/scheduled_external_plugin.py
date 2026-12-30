"""Run an installed, instance-bound external operation from the plugin scheduler."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys

from mcd_agent.custom_scripts import external_component_operation_input_fields, run_external_component_operation
from mcd_agent.instance_uid import canonical_instance_uid
from mcd_agent.mautic_local_context import load_cached_install

RUNNER = "external_plugin"
CAPABILITY = "scheduled-external-plugin-v1"
_IDENTITY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,117}-component")
_ACTION = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_RECEIPT_STATUS = re.compile(r"[a-z][a-z0-9_]{0,95}")


def command_args(config, inst, root: str, definition: dict) -> list[str]:
    identity = definition.get("identity")
    action = definition.get("name")
    uid = canonical_instance_uid(getattr(inst, "instance_uid", None))
    if (set(definition) != {"runner", "identity", "name"}
            or not isinstance(identity, str) or not _IDENTITY.fullmatch(identity)
            or not isinstance(action, str) or not _ACTION.fullmatch(action)
            or not uid or not Path(root).is_absolute()):
        raise ValueError("scheduled_external_plugin_invalid")
    return [sys.executable, "-m", "mcd_agent.scheduled_external_plugin", "--config", config.config_file_path,
            "--identity", identity, "--action", action, "--instance-uid", uid, "--root", root]


def invoke(config, *, identity: str, action: str, instance_uid: str, root: str) -> tuple[int, dict]:
    try:
        install = load_cached_install(config, instance_uid=instance_uid, root=root)
        if install.root != root or canonical_instance_uid(install.instance_uid) != instance_uid:
            raise ValueError("scheduled_external_plugin_binding_changed")
        if set(external_component_operation_input_fields(config, identity=identity, operation=action)) != {"instance_uid", "root"}:
            raise ValueError("scheduled_external_plugin_requires_instance_scope")
        rc, output = run_external_component_operation(
            config, identity=identity, operation=action,
            operation_input={"instance_uid": instance_uid, "root": root}, installed_only=True,
        )
        if rc:
            reason = output if _RECEIPT_STATUS.fullmatch(output) else "scheduled_external_plugin_failed"
            return 1, {"status": "error", "error_code": reason}
        payload = json.loads(output)
        status = payload.get("status") if isinstance(payload, dict) else None
        if not isinstance(status, str) or not _RECEIPT_STATUS.fullmatch(status):
            raise ValueError("scheduled_external_plugin_result_invalid")
        if status in {"error", "failed"}:
            error = payload.get("error_code")
            if not isinstance(error, str) or not _RECEIPT_STATUS.fullmatch(error):
                error = "scheduled_external_plugin_failed"
            return 1, {"status": "error", "error_code": error}
        return 0, {"status": status}
    except (OSError, ValueError, RuntimeError) as exc:
        error = str(exc)
        return 1, {"status": "error", "error_code": (
            error if _RECEIPT_STATUS.fullmatch(error) else "scheduled_external_plugin_failed"
        )}


def refresh_installed_plugins(cfg) -> None:
    """Refresh selected components for declared schedules with an installed bundle."""
    from mcd_agent.custom_scripts import external_component_preflight
    from mcd_agent.inventory import InstanceInventory
    from mcd_agent.plugin_operations import effective_values, operations_for_instance, scheduled_tasks

    identities = set()
    with InstanceInventory(cfg.state_db_path, read_only=True) as inventory:
        for inst in inventory.list_instances():
            for item in operations_for_instance(cfg, inst):
                if item["operation"].get("mode") != "scheduled":
                    continue
                values = effective_values(cfg, inst, item)
                for task in scheduled_tasks(item):
                    schedule = task.get("schedule") or item["operation"].get("schedule") or {}
                    if not values.get(schedule.get("enabled_field", "enabled"), True):
                        continue
                    command = task.get("command")
                    if isinstance(command, dict) and command.get("runner") == RUNNER:
                        identity = command.get("identity")
                        if isinstance(identity, str) and _IDENTITY.fullmatch(identity):
                            identities.add(identity)
    for identity in sorted(identities):
        external_component_preflight(cfg, identity=identity, update_plugins=True)


def main() -> int:
    from mcd_agent.config import load_config

    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("config", "identity", "action", "instance-uid", "root"):
        parser.add_argument("--" + flag, required=True)
    args = parser.parse_args()
    cfg = load_config(args.config, allow_recover_from_mcc=False)
    rc, result = invoke(cfg, identity=args.identity, action=args.action, instance_uid=args.instance_uid, root=args.root)
    # The existing scheduler captures stdout in telemetry. Never return the
    # component's arguments, snapshot or unfiltered diagnostics to that log.
    print(json.dumps(result), flush=True)
    return rc


if __name__ == "__main__":
    sys.exit(main())
