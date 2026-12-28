"""Declarations for existing MCD-owned Mautic/task handlers in both lines."""
from __future__ import annotations

from mcd_agent.operation_support import NativeOperation


def native_mautic_operations(*, console_selector: str = "instance_uid"):
    # These are actual management handlers, not OS recipes or parser guesses.
    from mcd_agent.cli import _run_manual_command_with_scheduler, _run_cache_hard_clear_cluster_aware, _plugin_job_cli
    from mcd_agent.admin_user import reset_admin_password
    from mcd_agent.plugins import run_plugins_interactive
    from mcd_mautic_queue_provider.twig_cache import OPERATION_ID, clear_twig_cache, supports_instance

    uid = {"name": "instance_uid", "flag": "--instance-uid", "type": "string"}
    root = {"name": "root", "flag": "--root", "type": "path"}
    if console_selector not in {"instance_uid", "root"}:
        raise ValueError("operation_support_console_selector_invalid")
    selector = uid if console_selector == "instance_uid" else root
    binding = {console_selector: "instance_uid" if console_selector == "instance_uid" else "application_root"}
    selectors = [selector]
    if console_selector == "root":
        selectors += [{"name":"php_bin","flag":"--php-bin","type":"path"}, {"name":"run_as_user","flag":"--run-as-user","type":"string"}]
        binding = {**binding,"php_bin":"_php_bin","run_as_user":"_run_as_user"}
    rows = []
    from mcd_agent.mautic_patch_operation import run as patch_operation
    rows.append(NativeOperation("mautic-patch:apply", patch_operation, {
        "tokens": ["mautic-patch", "apply"], "inputs": {"required": [uid,
            {"name": "run_id", "flag": "--run-id", "type": "string"}], "optional": [
            {"name": "patch_id", "flag": "--patch-id", "type": "string"},
            {"name": "phase", "flag": "--phase", "type": "string"}]},
        "fixed_arguments": ["--json"], "metadata_arguments": []}, scope="instance",
        runtime_operation="mautic-patch-catalog-v1", instance_bindings={"instance_uid": "instance_uid"}))
    for capability, command in (
        ("segment_update", "segments:update"), ("campaign_update", "campaigns:update"),
        ("campaign_rebuild", "campaigns:rebuild"), ("campaign_trigger", "campaigns:trigger"),
        ("import_run", "import"), ("cache_clear", "cache:clear"), ("cache_warmup", "cache:warmup"),
    ):
        rows.append(NativeOperation("mautic-console:" + capability, _run_manual_command_with_scheduler, {
            "tokens": ["exec"], "inputs": {"required": selectors, "optional": [
                {"name": "instance_id", "flag": "--instance-id", "type": "string"}
            ] if capability not in {"cache_clear", "cache_warmup"} else []},
            "fixed_arguments": ["--command", command], "metadata_arguments": []},
            scope="instance", runtime_operation="console-jobs", instance_bindings=binding))
    rows.append(NativeOperation("mautic-cache:hard", _run_cache_hard_clear_cluster_aware, {
        "tokens": ["cache:hard"], "inputs": {"required": [root], "optional": []},
        "fixed_arguments": [], "metadata_arguments": []}, scope="instance", runtime_operation="cache",
        instance_bindings={"root": "application_root"}))
    rows.append(NativeOperation(OPERATION_ID, clear_twig_cache, {
        "tokens": ["cache:twig"], "inputs": {"required": [uid], "optional": []},
        "fixed_arguments": [], "metadata_arguments": []}, scope="instance", runtime_operation="filesystem-operations",
        instance_bindings={"instance_uid": "instance_uid"}, supports_instance=supports_instance))
    rows.append(NativeOperation("mautic-admin:reset_password", reset_admin_password, {
        "tokens": ["admin:reset-password"], "inputs": {"required": [root] + [
            {"name": name, "flag": "--" + name.replace("_", "-"), "type": "string"}
            for name in ("username", "email", "first_name", "last_name", "password_hash")], "optional": []},
        "fixed_arguments": ["--json"], "metadata_arguments": []}, scope="instance", runtime_operation="reset-password",
        instance_bindings={"root": "application_root"}))
    rows.append(NativeOperation("mautic-plugins:inventory", run_plugins_interactive, {
        "tokens": ["plugins"], "inputs": {"required": [uid], "optional": []},
        "fixed_arguments": ["--catalog-json"], "metadata_arguments": []}, scope="instance", runtime_operation="plugin-inventory",
        instance_bindings={"instance_uid": "instance_uid"}))
    rows.append(NativeOperation("mautic-plugins:enqueue", _plugin_job_cli, {
        "tokens": ["plugin-job", "enqueue"], "inputs": {"required": [uid] + [
            {"name": name, "flag": "--" + name.replace("_", "-"), "type": "string"}
            for name in ("plugin_uid", "action", "operation_id")], "optional": [
            {"name": "package_uid", "flag": "--package-uid", "type": "string"}]},
        "fixed_arguments": [], "metadata_arguments": []}, scope="instance", runtime_operation="plugin-install",
        instance_bindings={"instance_uid": "instance_uid"}))
    return tuple(rows)
