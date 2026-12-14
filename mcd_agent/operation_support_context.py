"""Read-only selection of one locally registered instance for compatibility."""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
from typing import Any


def selected_instance(config: Any, uid: str, *, expected_root: str | None = None,
                      expected_domain: str | None = None, include_retired: bool = False) -> dict[str, Any]:
    from mcd_agent.instance_uid import canonical_instance_uid
    from mcd_agent.instance_identity import read_instance_state, read_instance_identity, pending_migration_target, read_retired_instance_record
    from mcd_agent.mautic_version_cache import read_cached_mautic_version
    from mcd_agent.state_db import connect_state_db

    requested = canonical_instance_uid(uid)
    if not requested:
        raise ValueError("operation_support_instance_invalid")
    path = Path(config.state_db_path).absolute()
    connection = connect_state_db(path.as_uri() + "?mode=ro", uri=True, read_only=True,
                                  row_factory=sqlite3.Row)
    try:
        # Select only non-secret fields. Opening a compatibility query must not
        # initialize inventory, migrate a schema, or create a secret-store key.
        columns = {row[1] for row in connection.execute("PRAGMA table_info(instances)")}
        optional = ",".join(name if name in columns else "NULL AS " + name for name in ("runtime_php_bin", "runtime_user", "instance_code", "source", "mautic_context_json", "console_path"))
        query = "SELECT instance_uid,root,primary_domain,install_type,runtime,runtime_capabilities_json," + optional + " FROM instances WHERE instance_uid=?"
        arguments = (requested,)
        if include_retired:
            if expected_root is None or expected_domain is None:
                raise ValueError('operation_support_instance_locator_required')
            query = query.replace('WHERE instance_uid=?', 'WHERE root=? AND primary_domain=?')
            arguments = (expected_root, expected_domain)
        rows = connection.execute(query, arguments).fetchall()
    finally:
        connection.close()
    if include_retired and not rows and expected_root and expected_domain:
        # A retired artifact can remain intentionally outside the active
        # inventory table.  Its exact local .mcd record is authoritative for
        # this explicitly scoped delete operation; do not scan or adopt it.
        local = read_retired_instance_record(expected_root)
        if local is not None:
            if (canonical_instance_uid(str(local.get("instance_uid") or "")) != requested
                    or str(local.get("primary_domain") or "").lower().rstrip(".") != expected_domain.lower().rstrip(".")):
                raise ValueError("operation_support_instance_mismatch")
            rows = [{
                "instance_uid": local["instance_uid"],
                "root": local["root"],
                "primary_domain": local["primary_domain"],
                "install_type": local.get("install_type"),
                "runtime": "host",
                "runtime_capabilities_json": "[]",
                "runtime_php_bin": None,
                "runtime_user": None,
                "instance_code": local.get("instance_code"),
                "source": local.get("source") or "artifact",
                "mautic_context_json": None,
                "console_path": None,
            }]
    if len(rows) != 1:
        raise ValueError("operation_support_instance_not_current")
    row = dict(rows[0])
    root = str(row["root"] or "")
    domain = str(row["primary_domain"] or "")
    if (not root or not Path(root).is_absolute() or Path(root) == Path('/') or '..' in Path(root).parts
            or Path(root).is_symlink() or (not include_retired and not Path(root).is_dir())):
        raise ValueError("operation_support_instance_not_current")
    if expected_root is not None and (not Path(expected_root).is_absolute() or Path(expected_root).resolve() != Path(root).resolve()):
        raise ValueError("operation_support_instance_mismatch")
    if expected_domain is not None and expected_domain != domain:
        raise ValueError("operation_support_instance_mismatch")
    observed_uid = canonical_instance_uid(row['instance_uid'])
    if observed_uid != requested and (not include_retired or observed_uid != domain):
        raise ValueError('operation_support_instance_mismatch')
    state = read_instance_state(root)
    local_record = None
    if include_retired:
        local_record = read_retired_instance_record(root)
    identity = read_instance_identity(root)
    for evidence in (state, identity):
        if evidence and (evidence.get("instance_uid") and canonical_instance_uid(evidence["instance_uid"]) != requested
                         or evidence.get("primary_domain") and evidence["primary_domain"] != domain):
            raise ValueError("operation_support_instance_mismatch")
    profile = str((state or {}).get("profile") or ("artifact" if local_record else "active"))
    local = json.loads(row.get("mautic_context_json") or "null")
    version = read_cached_mautic_version(root) or (local or {}).get("source_version") or ""
    layout = {}
    if local is not None:
        from types import SimpleNamespace
        from mcd_agent.mautic_local_context import cached_local_context
        try:
            verified = cached_local_context(SimpleNamespace(instance_uid=row["instance_uid"],root=root,
                console_path=row["console_path"],db=None,mautic_context=local))
            layout = {"project_root": verified["layout"]["project_root"],
                "mautic_application_root": verified["context"]["application_root"],
                "console_relative_path": verified["layout"]["console_relative_path"]}
        except ValueError:
            pass
    capabilities = json.loads(row["runtime_capabilities_json"] or "[]")
    if not isinstance(capabilities, list) or any(not isinstance(item, str) for item in capabilities):
        raise ValueError("operation_support_instance_invalid")
    return {**layout, "instance_uid": requested, "application_root": root, "primary_domain": domain,
            "health_url": str((local or {}).get("health_url") or ""),
            "php_bin": row.get("runtime_php_bin") or getattr(config,"php_bin","/usr/bin/php"),
            "run_as_user": row.get("runtime_user") or getattr(config,"mautic_run_as_user","www-data"),
            "source_version": str(version), "install_type": str(row["install_type"] or ""),
            "runtime": str(row["runtime"] or "host"), "runtime_capabilities": capabilities,
            "_retired_context": include_retired, "_root_present": Path(root).is_dir(),
            "_instance_profile": profile, "_pending_target": pending_migration_target(root),
            "_instance_code": (identity or state or {}).get("instance_code") or row.get('instance_code') or "",
            "_php_bin": row.get("runtime_php_bin") or getattr(config, "php_bin", "/usr/bin/php"),
            "_run_as_user": row.get("runtime_user") or getattr(config, "mautic_run_as_user", "www-data")}


def public_instance(context: dict[str, Any]) -> dict[str, str]:
    return {key: context[key] for key in (
        "instance_uid", "application_root", "primary_domain", "source_version", "install_type")}
