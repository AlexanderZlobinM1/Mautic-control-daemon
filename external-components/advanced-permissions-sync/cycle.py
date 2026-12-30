"""One Advanced Permissions synchronization cycle through local and MCC APIs."""

from __future__ import annotations

import hashlib
import re
from uuid import UUID

MAX_SNAPSHOT_BYTES = 131_072
MCC_SCHEMA = "mcc-template-sync-v1"
LOCAL_SCHEMA = "advanced-permissions-local-sync-v1"
_SHA256 = re.compile(r"[0-9a-f]{64}")
_ERROR_CODE = re.compile(r"[a-z][a-z0-9_]{0,95}")
_MCC_STATUS = {"unassigned", "waiting_for_snapshot", "in_sync", "changed", "paused", "conflict"}


class SyncError(ValueError):
    pass


def _digest(value) -> str:
    if not isinstance(value, str) or not _SHA256.fullmatch(value):
        raise SyncError("synchronization_digest_invalid")
    return value


def _snapshot(value, digest: str) -> str:
    try:
        raw = value.encode("utf-8") if isinstance(value, str) else b""
    except UnicodeError as exc:
        raise SyncError("synchronization_snapshot_invalid") from exc
    if not 0 < len(raw) <= MAX_SNAPSHOT_BYTES or hashlib.sha256(raw).hexdigest() != digest:
        raise SyncError("synchronization_snapshot_invalid")
    return value


def _template(value) -> str:
    try:
        if not isinstance(value, str) or str(UUID(value)) != value:
            raise ValueError()
    except ValueError as exc:
        raise SyncError("synchronization_template_invalid") from exc
    return value


def _check_local(local, action, **fields) -> dict:
    answer = local({"schema": LOCAL_SCHEMA, "action": action, **fields})
    if not isinstance(answer, dict) or answer.get("schema") != LOCAL_SCHEMA:
        raise SyncError("synchronization_local_response_invalid")
    if answer.get("status") != "ok":
        code = answer.get("error_code")
        raise SyncError(code if isinstance(code, str) and _ERROR_CODE.fullmatch(code)
                        else "synchronization_local_failed")
    return answer


def _check_mcc(mcc, action, **fields) -> dict:
    answer = mcc({"schema": MCC_SCHEMA, "type": "advanced-permissions", "action": action, **fields})
    if (not isinstance(answer, dict) or answer.get("schema") != MCC_SCHEMA
            or answer.get("status") not in _MCC_STATUS):
        raise SyncError("synchronization_mcc_response_invalid")
    return answer


def synchronize(local, mcc) -> str:
    try:
        description = _check_local(local, "describe")
        mode = description.get("mode")
        if mode not in {"master", "receiver"}:
            raise SyncError("synchronization_local_mode_invalid")
        local_sha = _digest(description.get("sha256"))
        binding_sha = _digest(description.get("binding_sha256"))
    except SyncError:
        _check_mcc(mcc, "inspect", mode="unavailable")
        raise

    inspected = _check_mcc(mcc, "inspect", mode=mode, sha256=local_sha)
    status = inspected["status"]
    if status in {"unassigned", "in_sync", "paused", "conflict"}:
        return status
    template_id = _template(inspected.get("template_id"))
    published = inspected.get("sha256")
    if published is not None:
        published = _digest(published)
    if mode == "master":
        if published == local_sha:
            return "in_sync"
        exported = _check_local(local, "export", sha256=local_sha)
        if _digest(exported.get("sha256")) != local_sha:
            raise SyncError("synchronization_local_state_changed")
        return _check_mcc(mcc, "publish", template_id=template_id, base_sha256=published,
                          sha256=local_sha, snapshot=_snapshot(exported.get("snapshot"), local_sha))["status"]
    if published is None:
        return "waiting_for_snapshot"
    if published == local_sha:
        return "in_sync"
    fetched = _check_mcc(mcc, "fetch", template_id=template_id, sha256=published)
    if fetched["status"] != "changed":
        return fetched["status"]
    if fetched.get("template_id") != template_id or fetched.get("sha256") != published:
        raise SyncError("synchronization_assignment_changed")
    try:
        applied = _check_local(local, "apply", snapshot=_snapshot(fetched.get("snapshot"), published),
                               sha256=published, local_sha256=local_sha, binding_sha256=binding_sha)
        if _digest(applied.get("applied_sha256")) != published:
            raise SyncError("synchronization_apply_verification_failed")
    except SyncError as exc:
        _check_mcc(mcc, "result", template_id=template_id, sha256=published, error_code=str(exc))
        raise
    _check_mcc(mcc, "result", template_id=template_id, sha256=published, applied_sha256=published)
    return "in_sync"
