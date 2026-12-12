"""Read-only selection of one locally registered instance for compatibility."""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
from typing import Any


def selected_instance(config: Any, uid: str, *, expected_root: str | None = None,
                      expected_domain: str | None = None, include_retired: bool = False) -> dict[str, Any]:
    from mcd_agent.instance_uid import canonical_instance_uid
    from mcd_agent.instance_identity import read_instance_state, read_instance_identity, pending_migration_target
    from mcd_agent.mautic_version_cache import read_mautic_version_evidence_read_only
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
        optional = ",".join(name if name in columns else "NULL AS " + name for name in ("runtime_php_bin", "runtime_user", "instance_code", "source"))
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
    identity = read_instance_identity(root)
    for evidence in (state, identity):
        if evidence and (evidence.get("instance_uid") and canonical_instance_uid(evidence["instance_uid"]) != requested
                         or evidence.get("primary_domain") and evidence["primary_domain"] != domain):
            raise ValueError("operation_support_instance_mismatch")
    profile = str((state or {}).get("profile") or "active")
    version = read_mautic_version_evidence_read_only(root).get("version") or ""
    capabilities = json.loads(row["runtime_capabilities_json"] or "[]")
    if not isinstance(capabilities, list) or any(not isinstance(item, str) for item in capabilities):
        raise ValueError("operation_support_instance_invalid")
    return {"instance_uid": requested, "application_root": root, "primary_domain": domain,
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
