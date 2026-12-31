"""Static, migration-owned instance fallback state.

This module deliberately has no discovery, DNS, scheduler, cache, health or
version logic.  A migration writes a small immutable identity binding only
after its Mautic data path has succeeded.  The effective Mautic/PHP runtime
user owns the file so its recovery path can access it. Recovery consumers may read this
file explicitly, but it must never be treated as a source of DNS truth.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import stat
import tempfile
from typing import Any, Mapping


SCHEMA = "mcd-instance-fallback-v1"
RECEIPT_SCHEMA = "mcd-instance-fallback-receipt-v1"
_ROLES = {"active", "migration_artifact"}
_SHA256_RE = re.compile(r"^(?:sha256:)?[0-9a-f]{64}$")


class InstanceFallbackError(ValueError):
    """Bounded failure for migration fallback state."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _text(value: object, code: str, *, maximum: int = 1024) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise InstanceFallbackError(code)
    result = value.strip()
    if len(result) > maximum:
        raise InstanceFallbackError(code)
    return result


def _absolute_path(value: object, code: str) -> str:
    path = Path(_text(value, code)).expanduser()
    if not path.is_absolute() or path.is_symlink():
        raise InstanceFallbackError(code)
    return str(path.resolve())


def _sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _canonical_bytes(value: Mapping[str, Any]) -> bytes:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _owner(value: object) -> tuple[str, int, int]:
    """Resolve the registered web-runtime identity without a fallback account."""

    raw = _text(value, "instance_fallback_runtime_user_invalid", maximum=128)
    try:
        if re.fullmatch(r"[0-9]+:[0-9]+", raw):
            uid_s, gid_s = raw.split(":", 1)
            return raw, int(uid_s), int(gid_s)
        if raw.isdigit():
            account = pwd.getpwuid(int(raw))
        else:
            account = pwd.getpwnam(raw)
    except KeyError as exc:
        raise InstanceFallbackError("instance_fallback_runtime_user_unavailable") from exc
    return raw, int(account.pw_uid), int(account.pw_gid)


def _set_runtime_owner_tree(directory: Path, owner_uid: int, owner_gid: int) -> None:
    """Make the MCD-owned ``.mcd`` namespace private to its runtime user.

    This path is created and maintained exclusively by this module.  Reject
    links and special files rather than following or changing an unexpected
    object outside that namespace.
    """

    def _apply(path: Path, *, directory_entry: bool) -> None:
        try:
            metadata = path.lstat()
        except OSError as exc:
            raise InstanceFallbackError("instance_fallback_directory_invalid") from exc
        expected = stat.S_ISDIR(metadata.st_mode) if directory_entry else stat.S_ISREG(metadata.st_mode)
        if not expected or stat.S_ISLNK(metadata.st_mode):
            raise InstanceFallbackError("instance_fallback_directory_invalid")
        try:
            os.chown(path, owner_uid, owner_gid, follow_symlinks=False)
            path.chmod(0o700 if directory_entry else 0o600)
        except OSError as exc:
            raise InstanceFallbackError("instance_fallback_write_failed") from exc

    def _walk(current: Path) -> None:
        _apply(current, directory_entry=True)
        try:
            entries = list(os.scandir(current))
        except OSError as exc:
            raise InstanceFallbackError("instance_fallback_write_failed") from exc
        for entry in entries:
            child = Path(entry.path)
            if entry.is_symlink():
                raise InstanceFallbackError("instance_fallback_directory_invalid")
            if entry.is_dir(follow_symlinks=False):
                _walk(child)
            elif entry.is_file(follow_symlinks=False):
                _apply(child, directory_entry=False)
            else:
                raise InstanceFallbackError("instance_fallback_directory_invalid")

    _walk(directory)


def fallback_path(application_root: str | Path) -> Path:
    """Return the fixed sibling state path for the registered instance root.

    For ``.../public_html`` this is exactly
    ``.../.mcd/instance-state.json``.  We do not derive a domain or any other
    host property from the filesystem layout.
    """

    root = Path(_absolute_path(str(application_root), "instance_fallback_root_invalid"))
    return root.parent / ".mcd" / "instance-state.json"


def _payload(
    *,
    canonical_domain: str,
    instance_uid: str | None,
    instance_code: str | None,
    application_root: str,
    install_type: str,
    local_host: str,
    local_root: str,
    active_host: str,
    active_root: str,
    role: str,
    migration_receipt_revision: str,
    migration_receipt_digest: str,
) -> dict[str, Any]:
    if role not in _ROLES:
        raise InstanceFallbackError("instance_fallback_role_invalid")
    payload: dict[str, Any] = {
        "schema": SCHEMA,
        "canonical_domain": _text(canonical_domain, "instance_fallback_domain_invalid", maximum=253).lower().rstrip("."),
        "application_root": _absolute_path(application_root, "instance_fallback_root_invalid"),
        "install_type": _text(install_type, "instance_fallback_install_type_invalid", maximum=64),
        "local": {
            "host": _text(local_host, "instance_fallback_local_binding_invalid", maximum=253),
            "root": _absolute_path(local_root, "instance_fallback_local_binding_invalid"),
        },
        "active": {
            "host": _text(active_host, "instance_fallback_active_binding_invalid", maximum=253),
            "root": _absolute_path(active_root, "instance_fallback_active_binding_invalid"),
        },
        "role": role,
        "provenance": {
            "migration_receipt_revision": _text(migration_receipt_revision, "instance_fallback_provenance_invalid", maximum=128),
            "migration_receipt_digest": _text(migration_receipt_digest, "instance_fallback_provenance_invalid", maximum=72).lower(),
        },
    }
    if not _SHA256_RE.fullmatch(payload["provenance"]["migration_receipt_digest"]):
        raise InstanceFallbackError("instance_fallback_provenance_invalid")
    if instance_uid:
        payload["instance_uid"] = _text(instance_uid, "instance_fallback_instance_identity_invalid", maximum=255)
    if instance_code:
        payload["instance_code"] = _text(instance_code, "instance_fallback_instance_identity_invalid", maximum=255)
    return payload


def write_fallback(
    *,
    canonical_domain: str,
    instance_uid: str | None,
    instance_code: str | None,
    application_root: str,
    install_type: str,
    local_host: str,
    local_root: str,
    active_host: str,
    active_root: str,
    role: str,
    runtime_user: str,
    migration_receipt_revision: str,
    migration_receipt_digest: str,
) -> dict[str, Any]:
    """Atomically write a runtime-user-owned static migration fallback and receipt."""

    if os.geteuid() != 0:
        raise InstanceFallbackError("instance_fallback_root_required")
    if role not in _ROLES:
        raise InstanceFallbackError("instance_fallback_role_invalid")
    owner_user, owner_uid, owner_gid = _owner(runtime_user)
    payload = _payload(
        canonical_domain=canonical_domain,
        instance_uid=instance_uid,
        instance_code=instance_code,
        application_root=application_root,
        install_type=install_type,
        local_host=local_host,
        local_root=local_root,
        active_host=active_host,
        active_root=active_root,
        role=role,
        migration_receipt_revision=migration_receipt_revision,
        migration_receipt_digest=migration_receipt_digest,
    )
    raw = _canonical_bytes(payload) + b"\n"
    path = fallback_path(payload["local"]["root"])
    directory = path.parent
    if directory.exists() and (directory.is_symlink() or not directory.is_dir()):
        raise InstanceFallbackError("instance_fallback_directory_invalid")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    _set_runtime_owner_tree(directory, owner_uid, owner_gid)
    descriptor, temporary_name = tempfile.mkstemp(prefix=".instance-state.", dir=str(directory))
    temporary = Path(temporary_name)
    try:
        os.fchmod(descriptor, 0o600)
        os.fchown(descriptor, owner_uid, owner_gid)
        with os.fdopen(descriptor, "wb") as handle:
            descriptor = -1
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        _set_runtime_owner_tree(directory, owner_uid, owner_gid)
        try:
            directory_fd = os.open(directory, os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError:
            pass
    except OSError as exc:
        raise InstanceFallbackError("instance_fallback_write_failed") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
    return {
        "schema": RECEIPT_SCHEMA,
        "status": "succeeded",
        "path": str(path),
        "digest": "sha256:" + _sha256(raw),
        "role": role,
        "owner": {"user": owner_user, "uid": owner_uid, "gid": owner_gid},
        "local": dict(payload["local"]),
        "active": dict(payload["active"]),
        "migration_receipt": dict(payload["provenance"]),
    }


def read_fallback(application_root: str | Path) -> dict[str, Any] | None:
    """Read a verified static fallback for explicit recovery only.

    This helper intentionally performs no discovery and is not used for DNS
    inference, routine inventory rescan, health, metrics or version reads.
    """

    path = fallback_path(application_root)
    if path.is_symlink() or not path.is_file():
        return None
    try:
        raw = path.read_bytes()
        payload = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or payload.get("schema") != SCHEMA or payload.get("role") not in _ROLES:
        return None
    return payload
