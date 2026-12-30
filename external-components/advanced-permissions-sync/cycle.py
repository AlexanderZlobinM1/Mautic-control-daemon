"""One Advanced Permissions synchronization cycle through local and MCC APIs."""

from __future__ import annotations

import hashlib
import re
from uuid import UUID

MAX_SNAPSHOT_BYTES = 131_072
MAX_BOOTSTRAP_BYTES = 65_536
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


def _snapshot(value, digest: str, *, limit: int = MAX_SNAPSHOT_BYTES) -> str:
    try:
        raw = value.encode("utf-8") if isinstance(value, str) else b""
    except UnicodeError as exc:
        raise SyncError("synchronization_snapshot_invalid") from exc
    if not 0 < len(raw) <= limit or hashlib.sha256(raw).hexdigest() != digest:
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
    return _fetch_and_apply(local, mcc, {"template_id": template_id, "sha256": published}, local_sha, binding_sha)


def _fetch_and_apply(
    local, mcc, ref: dict, local_sha: str, binding_sha: str, *,
    offered: bool = False, snapshot: str | None = None, cached_offer: dict | None = None,
) -> str:
    published = ref["sha256"]
    if snapshot is None and cached_offer is None:
        fetched = _check_mcc(mcc, "fetch", **ref)
        if fetched["status"] != "changed":
            return fetched["status"]
        if any(fetched.get(key) != value for key, value in ref.items()):
            raise SyncError("synchronization_assignment_changed")
        snapshot = fetched.get("snapshot")
    try:
        if snapshot is not None or cached_offer is None:
            source = {"snapshot": _snapshot(snapshot, published)}
        else:
            source = {"template_id": ref["template_id"], "bootstrap_sha256": cached_offer["bootstrap_sha256"]}
        applied = _check_local(local, "apply", **source, sha256=published,
                               local_sha256=local_sha, binding_sha256=binding_sha)
        if _digest(applied.get("applied_sha256")) != published:
            raise SyncError("synchronization_apply_verification_failed")
    except SyncError as exc:
        if offered and str(exc) == "binding_keys_mismatch":
            return "awaiting_confirmation"
        _check_mcc(mcc, "result", **ref, error_code=str(exc))
        raise
    _check_mcc(mcc, "result", **ref, applied_sha256=published)
    return "in_sync"


def _bootstrap_content(mcc, ref: dict, missing: set[str]) -> dict:
    reply = _check_mcc(mcc, "bootstrap_fetch", **ref,
                       include_snapshot="snapshot" in missing, include_bootstrap="bootstrap" in missing)
    if reply["status"] not in {"changed", "in_sync"} or any(reply.get(key) != value for key, value in ref.items()):
        raise SyncError("synchronization_assignment_changed")
    content = {}
    if "snapshot" in missing:
        content["snapshot"] = _snapshot(reply.get("snapshot"), ref["sha256"])
    if "bootstrap" in missing:
        content["bootstrap"] = _snapshot(reply.get("bootstrap"), ref["bootstrap_sha256"], limit=MAX_BOOTSTRAP_BYTES)
    return content


def _offer_bootstrap(local, mcc, ref: dict) -> tuple[bool, str | None, bool]:
    supports_reuse = True
    try:
        offer = _check_local(local, "bootstrap_offer", **ref)
    except SyncError as exc:
        if str(exc) != "invalid_request":
            raise
        # Advanced Permissions 1.5.0 requires both bytes for bootstrap_offer.
        supports_reuse = False
        offer = {"accepted": False, "missing": ["snapshot", "bootstrap"]}
    content = {}
    if offer.get("accepted") is False:
        missing = offer.get("missing")
        if (not isinstance(missing, list) or not missing
                or any(field not in ("snapshot", "bootstrap") for field in missing)):
            raise SyncError("synchronization_bootstrap_offer_invalid")
        content = _bootstrap_content(mcc, ref, set(missing))
        offer = _check_local(local, "bootstrap_offer", **ref, **content)
    if offer.get("accepted") is not True:
        raise SyncError("synchronization_bootstrap_offer_invalid")
    pending = _check_local(local, "bootstrap_pending").get("pending")
    if pending is None:
        return False, content.get("snapshot"), supports_reuse
    request = pending.get("request_id") if isinstance(pending, dict) else None
    if (not isinstance(request, str) or not re.fullmatch(r"[0-9a-f]{32}", request)
            or any(pending.get(key) != value for key, value in ref.items())):
        raise SyncError("synchronization_bootstrap_request_invalid")
    # Revalidate the assignment and both digests, using the already accepted
    # local offer for the transaction.
    _bootstrap_content(mcc, ref, set())
    result = _check_local(local, "bootstrap_apply", request_id=request, **ref)
    if type(result.get("created")) is not int or result["created"] < 0:
        raise SyncError("synchronization_bootstrap_result_invalid")
    return True, content.get("snapshot"), supports_reuse


def publish_bootstrap(local, mcc, digest: str) -> str:
    digest = _digest(digest)
    try:
        attachment = _check_local(local, "bootstrap_export", sha256=digest)
    except SyncError as exc:
        if str(exc) in {"not_master", "local_state_changed"}:
            return "waiting_for_snapshot"
        raise
    if attachment.get("sha256") != digest:
        raise SyncError("synchronization_local_state_changed")
    # The registered state already committed the canonical snapshot. Inspect
    # supplies the template ID and confirms the digest without exporting roles.
    observed = _check_mcc(mcc, "inspect", mode="master", sha256=digest)
    if observed.get("sha256") != digest or observed["status"] in {"paused", "conflict", "unassigned"}:
        return "waiting_for_snapshot"
    template_id = _template(observed.get("template_id"))
    attachment_sha = _digest(attachment.get("bootstrap_sha256"))
    payload = _snapshot(attachment.get("bootstrap"), attachment_sha, limit=MAX_BOOTSTRAP_BYTES)
    reply = _check_mcc(mcc, "bootstrap_publish", template_id=template_id, sha256=digest,
                       bootstrap_sha256=attachment_sha, bootstrap=payload)
    if reply.get("bootstrap_sha256") != attachment_sha:
        raise SyncError("synchronization_bootstrap_result_invalid")
    return "in_sync"


def reconcile_receiver(local, mcc, assignment: dict, *, bootstrap_enabled: bool) -> str:
    description = _check_local(local, "describe")
    if description.get("mode") != "receiver":
        return "unassigned"
    if assignment["template_id"] is None:
        if bootstrap_enabled:
            _check_local(local, "bootstrap_clear")
        return "unassigned"
    template_id = _template(assignment["template_id"])
    if assignment["sha256"] is None:
        return "waiting_for_snapshot"
    digest = _digest(assignment["sha256"])
    ref = {"template_id": template_id, "sha256": digest}
    local_sha = _digest(description.get("sha256"))
    created = False
    offered = False
    snapshot = None
    cached_offer = None
    if bootstrap_enabled:
        attachment = assignment.get("bootstrap_sha256")
        if attachment is not None:
            offer_ref = {**ref, "bootstrap_sha256": _digest(attachment)}
            created, snapshot, supports_reuse = _offer_bootstrap(local, mcc, offer_ref)
            if supports_reuse:
                cached_offer = offer_ref
            offered = not created
            if created:
                description = _check_local(local, "describe")
                if description.get("mode") != "receiver":
                    return "unassigned"
                local_sha = _digest(description.get("sha256"))
        else:
            _check_local(local, "bootstrap_clear")

    if local_sha == digest:
        if created:
            _check_mcc(mcc, "result", **ref, applied_sha256=digest)
        return "in_sync"
    if created:
        # Creating missing roles preserves existing role matrices. The next
        # ordinary settings exchange applies any remaining differences.
        return "bootstrap_completed"
    observed = _check_mcc(mcc, "inspect", mode="receiver", sha256=local_sha)
    if observed["status"] in {"paused", "unassigned", "conflict"}:
        return observed["status"]
    if any(observed.get(key) != value for key, value in ref.items()):
        raise SyncError("synchronization_assignment_changed")
    return _fetch_and_apply(local, mcc, ref, local_sha, _digest(description.get("binding_sha256")),
                            offered=offered, snapshot=snapshot, cached_offer=cached_offer)
