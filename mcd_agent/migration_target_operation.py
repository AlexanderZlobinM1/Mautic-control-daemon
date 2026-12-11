"""Bind existing migration staging metadata to one control-plane operation.

This module contains identity/data validation only.  Resource cleanup belongs
to the native 1.6 implementation or the external 1.7 OS component.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any

from mcd_agent.instance_identity import validate_instance_code, validate_mcc_instance_uid

TARGET_SCHEMA = "mcd-instance-migration-target-v1"
_OPERATION = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
_DATABASE = re.compile(r"[A-Za-z0-9_$-]{1,64}\Z")


def target_operation_binding(*, operation_id: str, target: Path,
                             domains: list[str], instance_uid: str | None,
                             instance_code: str | None, target_db_name: str,
                             target_db_user: str) -> dict[str, Any]:
    if not isinstance(operation_id, str) or not _OPERATION.fullmatch(operation_id):
        raise ValueError("target_cleanup_binding_invalid")
    if not domains or not _DATABASE.fullmatch(target_db_name) or not _DATABASE.fullmatch(target_db_user):
        raise ValueError("target_cleanup_binding_invalid")
    return {
        "operation_id": operation_id,
        "instance_uid": validate_mcc_instance_uid(instance_uid),
        "instance_code": validate_instance_code(instance_code),
        "target_root": str(target),
        "domains": list(domains),
        "target_db_name": target_db_name,
        "target_db_user": target_db_user,
    }


def atomic_marker_write(path: Path, payload: dict[str, Any]) -> None:
    """Keep the existing marker/receipt atomic without changing parent modes."""
    fd, raw = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(raw)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, sort_keys=True, separators=(",", ":"))
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def bind_received_target(marker: Path, binding: dict[str, Any]) -> dict[str, Any]:
    if marker.is_symlink() or marker.stat().st_size > 65536:
        raise ValueError("target_cleanup_ownership_mismatch")
    value = json.loads(marker.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or value.get("schema") != TARGET_SCHEMA:
        raise ValueError("target_cleanup_ownership_missing")
    for key in ("instance_uid", "instance_code", "domains"):
        if value.get(key) != binding[key]:
            raise ValueError("target_cleanup_ownership_mismatch")
    value.update(binding)
    value["target_root_created"] = True
    # DB ownership is recorded by the actual importer, never inferred from
    # a caller's requested database/user or the transferred source config.
    for key in ("database_created", "database_user_created_hosts", "database_user_preexisting_hosts"):
        value.pop(key, None)
    atomic_marker_write(marker, value)
    return value
