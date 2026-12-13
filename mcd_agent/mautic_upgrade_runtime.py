"""Selected upgrade facts in the existing MCD operation journal and inventory."""
from __future__ import annotations

import hashlib
import json

from mcd_agent.state_db import connect_state_db


def operation_key(run_id):
    # Reuse the already deployed command intent identity and runtime_sync table.
    return "scenario_command:" + hashlib.sha256(json.dumps(
        ["mautic-upgrade", run_id], separators=(",", ":")).encode()).hexdigest()


def active_context(config, instance_uid, run_id):
    conn = connect_state_db(config.state_db_path)
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='runtime_sync'").fetchone():
            return None
        row = conn.execute("SELECT payload_json FROM runtime_sync WHERE key=?", (operation_key(run_id),)).fetchone()
        value = json.loads(row[0]) if row else {}
        if (value.get("phase") == "started" and value.get("instance_uid") == instance_uid
                and value.get("operation_id") == run_id):
            return value.get("upgrade_context")
        return None
    finally:
        conn.close()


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
