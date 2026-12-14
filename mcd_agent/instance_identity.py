"""MCC-owned instance identity accepted and persisted by MCD.

MCD deliberately does not mint new MCC identities.  It only validates the
identity supplied by MCC, keeps it beside the installation and returns the
observed values in operation receipts.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
from stat import S_ISREG
from typing import Any


INSTANCE_IDENTITY_MARKER = ".mcd-instance-identity.json"
INSTANCE_IDENTITY_SCHEMA = "mcd-instance-identity-v1"
INSTANCE_STATE_RELATIVE_PATH = Path(".mcd") / "state" / "instance-state.json"
INSTANCE_STATE_SCHEMA = "mcd-instance-state-profile-v1"
INSTANCE_STATE_VERSION = 1
INSTANCE_STATE_PROFILES = frozenset({"active", "artifact", "backup", "quarantine", "cluster", "unknown"})

# Crockford Base32, lower-case canonical form.  I, L, O and U are omitted;
# the agreed example ``7k4m2`` is valid in this alphabet.
_INSTANCE_CODE_RE = re.compile(r"^[0-9a-hj-km-np-tv-z]{5}$")
_INSTANCE_UID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,191}$")


def validate_instance_code(value: object) -> str:
    code = str(value or "").strip()
    if not _INSTANCE_CODE_RE.fullmatch(code):
        raise ValueError("instance_code must be a five-character lower-case Crockford Base32 code")
    return code


def validate_mcc_instance_uid(value: object) -> str:
    uid = str(value or "").strip()
    if not _INSTANCE_UID_RE.fullmatch(uid) or "@" in uid:
        raise ValueError("instance_uid must be a bare MCC UID without host qualification")
    return uid


def _marker_path(root: str | Path) -> Path:
    return Path(root) / INSTANCE_IDENTITY_MARKER


def read_instance_identity(root: str | Path) -> dict[str, str] | None:
    """Read a valid local identity marker; missing/invalid legacy markers are ignored."""
    path = _marker_path(root)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError):
        return None
    if not isinstance(raw, dict) or raw.get("schema") != INSTANCE_IDENTITY_SCHEMA:
        return None
    try:
        uid = validate_mcc_instance_uid(raw.get("instance_uid"))
        code = validate_instance_code(raw.get("instance_code"))
    except ValueError:
        return None
    root_value = str(raw.get("root") or "").strip()
    if root_value and Path(root_value).resolve() != Path(root).resolve():
        return None
    domain = str(raw.get("primary_domain") or "").strip().lower().rstrip(".")
    return {
        "instance_uid": uid,
        "instance_code": code,
        "primary_domain": domain,
        "root": str(Path(root).resolve()),
    }


def instance_state_path(root: str | Path) -> Path:
    """Return the only MCD-owned local instance-state evidence path."""
    return Path(root) / INSTANCE_STATE_RELATIVE_PATH


def _normalize_state_domain(value: object) -> str:
    return str(value or "").strip().lower().rstrip(".")


def _validate_state_payload(raw: object, root: str | Path) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("instance state must be an object")
    if raw.get("schema") != INSTANCE_STATE_SCHEMA:
        raise ValueError("instance state schema is invalid")
    if raw.get("version") != INSTANCE_STATE_VERSION:
        raise ValueError("instance state version is unsupported")
    profile = str(raw.get("profile") or "").strip().lower()
    if profile not in INSTANCE_STATE_PROFILES:
        raise ValueError("instance state profile is unknown")
    root_value = str(raw.get("root") or "").strip()
    root_path = Path(root).resolve(strict=False)
    if root_value and Path(root_value).resolve(strict=False) != root_path:
        raise ValueError("instance state root does not match the selected root")
    uid = str(raw.get("instance_uid") or "").strip()
    if uid:
        uid = validate_mcc_instance_uid(uid)
    code = str(raw.get("instance_code") or "").strip()
    if code:
        code = validate_instance_code(code)
    domain = _normalize_state_domain(raw.get("primary_domain"))
    ownership_confirmed = raw.get("ownership_confirmed")
    if not isinstance(ownership_confirmed, bool):
        raise ValueError("instance state ownership confirmation is invalid")
    cluster_id = str(raw.get("cluster_id") or "").strip()
    if profile == "cluster" and (not cluster_id or not ownership_confirmed):
        raise ValueError("cluster instance state is incomplete")
    return {
        "schema": INSTANCE_STATE_SCHEMA,
        "version": INSTANCE_STATE_VERSION,
        "profile": profile,
        "instance_uid": uid,
        "instance_code": code,
        "primary_domain": domain,
        "root": str(root_path),
        "ownership_confirmed": ownership_confirmed,
        "cluster_id": cluster_id,
    }


def read_instance_state(root: str | Path) -> dict[str, Any] | None:
    """Read versioned local state; invalid present evidence raises fail-closed."""
    path = instance_state_path(root)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError, TypeError) as exc:
        raise ValueError("instance state evidence is unreadable") from exc
    return _validate_state_payload(raw, root)


def read_retired_instance_record(root: str | Path) -> dict[str, Any] | None:
    """Read the exact local record for a retired artifact.

    Retired artifacts exist in two supported MCD generations: newer agents
    keep the profile under ``root/.mcd/state``; older migration agents keep
    the sibling ``parent/.mcd/instance-state.json`` fallback record.  This is
    an exact-path lookup, never a filesystem scan.  The embedded ``active``
    placement in the fallback record is provenance only and is deliberately
    not returned as the selected target.
    """
    root_path = Path(root).resolve(strict=False)
    records: list[dict[str, Any]] = []

    state = read_instance_state(root_path)
    if state is not None:
        if state["profile"] not in {"artifact", "unknown"}:
            return None
        records.append({
            "instance_uid": state["instance_uid"],
            "instance_code": state["instance_code"],
            "primary_domain": state["primary_domain"],
            "root": state["root"],
            "install_type": None,
            "source": "local-state",
        })

    sibling_path = root_path.parent / ".mcd" / "instance-state.json"
    if sibling_path.exists() and not sibling_path.is_symlink():
        try:
            sibling_raw = json.loads(sibling_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, TypeError) as exc:
            raise ValueError("retired instance sibling state unreadable") from exc
        if isinstance(sibling_raw, dict) and sibling_raw.get("schema") == INSTANCE_STATE_SCHEMA:
            sibling_state = _validate_state_payload(sibling_raw, root_path)
            if sibling_state["profile"] in {"artifact", "unknown"}:
                records.append({
                    "instance_uid": sibling_state["instance_uid"],
                    "instance_code": sibling_state["instance_code"],
                    "primary_domain": sibling_state["primary_domain"],
                    "root": sibling_state["root"],
                    "install_type": None,
                    "source": "sibling-state",
                })

    # Import lazily: instance_fallback is an optional recovery-format reader
    # and must not become part of ordinary inventory discovery.
    from mcd_agent.instance_fallback import read_fallback
    if sibling_path.parent.is_symlink():
        raise ValueError("retired instance sibling state directory is symlink")
    fallback = read_fallback(root_path)
    if fallback is not None:
        local = fallback.get("local")
        if (not isinstance(local, dict)
                or not str(local.get("root") or "").strip()
                or Path(str(local.get("root"))).resolve(strict=False) != root_path):
            raise ValueError("retired instance fallback root mismatch")
        domain = str(fallback.get("canonical_domain") or "").strip().lower().rstrip(".")
        uid = str(fallback.get("instance_uid") or "").strip()
        if not uid or not domain:
            raise ValueError("retired instance fallback identity incomplete")
        records.append({
            "instance_uid": uid,
            "instance_code": str(fallback.get("instance_code") or ""),
            "primary_domain": domain,
            "root": str(root_path),
            "install_type": str(fallback.get("install_type") or "") or None,
            "source": "local-fallback",
        })

    if not records:
        return None
    first = records[0]
    for candidate in records[1:]:
        for field in ("instance_uid", "instance_code", "primary_domain", "root"):
            left = str(first.get(field) or "").lower().rstrip(".") if field == "primary_domain" else str(first.get(field) or "")
            right = str(candidate.get(field) or "").lower().rstrip(".") if field == "primary_domain" else str(candidate.get(field) or "")
            if left != right:
                raise ValueError("retired instance local records conflict")
        if not first.get("install_type") and candidate.get("install_type"):
            first["install_type"] = candidate["install_type"]
    return first


def remove_retired_instance_record(root: str | Path, *, instance_uid: str | None = None,
                                   primary_domain: str | None = None) -> dict[str, Any]:
    """Remove only an exact, already-deleted artifact's sibling metadata.

    Older migration artifacts keep ``parent/.mcd/instance-state.json`` after
    the application root is removed.  That file is part of the artifact
    package, not a live registration.  It is removed only after the selected
    root is absent and its verified local identity matches; unrelated files or
    active-placement metadata are never traversed or deleted.
    """
    root_path = Path(root).resolve(strict=False)
    if root_path.exists():
        return {"status": "preserved", "reason": "selected_root_still_present"}
    from mcd_agent.instance_fallback import fallback_path
    path = fallback_path(root_path)
    if not path.exists() and not path.is_symlink():
        return {"status": "already_absent", "removed": False}
    if path.is_symlink() or path.parent.is_symlink():
        return {"status": "preserved", "reason": "artifact_metadata_symlink"}
    record = read_retired_instance_record(root_path)
    if record is None:
        return {"status": "preserved", "reason": "artifact_metadata_unverified"}
    domain = str(record.get("primary_domain") or "").strip().lower().rstrip(".")
    uid = str(record.get("instance_uid") or "").strip()
    if instance_uid is not None and uid != str(instance_uid):
        return {"status": "preserved", "reason": "artifact_metadata_uid_mismatch"}
    if primary_domain is not None and domain != str(primary_domain).strip().lower().rstrip("."):
        return {"status": "preserved", "reason": "artifact_metadata_domain_mismatch"}
    path.unlink()
    removed_parent_metadata = False
    try:
        path.parent.rmdir()
        removed_parent_metadata = True
    except OSError:
        pass
    removed_package_parent = False
    try:
        root_path.parent.rmdir()
        removed_package_parent = True
    except OSError:
        pass
    return {"status": "succeeded", "removed": True,
            "removed_parent_metadata": removed_parent_metadata,
            "removed_package_parent": removed_package_parent}


def write_instance_state(
    root: str | Path,
    *,
    profile: str,
    instance_uid: str | None = None,
    instance_code: str | None = None,
    primary_domain: str | None = None,
    ownership_confirmed: bool = False,
    cluster_id: str | None = None,
) -> dict[str, Any]:
    """Persist one versioned local state profile for fallback/evidence use."""
    root_path = Path(root)
    if not root_path.is_dir():
        raise ValueError(f"instance root is not a directory: {root_path}")
    payload = _validate_state_payload(
        {
            "schema": INSTANCE_STATE_SCHEMA,
            "version": INSTANCE_STATE_VERSION,
            "profile": profile,
            "instance_uid": instance_uid or "",
            "instance_code": instance_code or "",
            "primary_domain": primary_domain or "",
            "root": str(root_path.resolve()),
            "ownership_confirmed": ownership_confirmed,
            "cluster_id": cluster_id or "",
        },
        root_path,
    )
    path = instance_state_path(root_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=True, indent=2) + "\n", encoding="utf-8")
    tmp.chmod(0o600)
    tmp.replace(path)
    return payload


def write_instance_identity(
    root: str | Path,
    *,
    instance_uid: str,
    instance_code: str,
    primary_domain: str | None = None,
) -> dict[str, str]:
    """Persist the MCC identity atomically and return the actual marker state."""
    root_path = Path(root)
    if not root_path.is_dir():
        raise ValueError(f"instance root is not a directory: {root_path}")
    uid = validate_mcc_instance_uid(instance_uid)
    code = validate_instance_code(instance_code)
    domain = str(primary_domain or "").strip().lower().rstrip(".")
    payload: dict[str, Any] = {
        "schema": INSTANCE_IDENTITY_SCHEMA,
        "instance_uid": uid,
        "instance_code": code,
        "primary_domain": domain,
        "root": str(root_path.resolve()),
        "updated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    marker = _marker_path(root_path)
    tmp = marker.with_name(f".{marker.name}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=True, indent=2) + "\n", encoding="utf-8")
    tmp.chmod(0o600)
    tmp.replace(marker)
    return {
        "instance_uid": uid,
        "instance_code": code,
        "primary_domain": domain,
        "root": str(root_path.resolve()),
    }


def identity_readback(
    root: str | Path,
    *,
    instance_uid: str | None = None,
    instance_code: str | None = None,
    primary_domain: str | None = None,
) -> dict[str, str]:
    """Return observed identity, using explicit values only as a receipt fallback."""
    observed = read_instance_identity(root) or {}
    uid = observed.get("instance_uid") or (validate_mcc_instance_uid(instance_uid) if instance_uid else "")
    code = observed.get("instance_code") or (validate_instance_code(instance_code) if instance_code else "")
    domain = observed.get("primary_domain") or str(primary_domain or "").strip().lower().rstrip(".")
    return {
        "instance_uid": uid,
        "instance_code": code,
        "primary_domain": domain,
        "root": str(Path(root).resolve()),
    }



# Existing migration marker is the staging fence, not a second registry.
MIGRATION_TARGET_MARKER = ".mcd-instance-migration-target.json"


def pending_migration_target(root: str | Path) -> bool:
    path = Path(root) / MIGRATION_TARGET_MARKER
    return path.exists() or path.is_symlink()


def verified_migration_target(root: str | Path) -> dict[str, Any]:
    """Bind the existing verified staging marker to the durable MCC identity."""
    path = Path(root) / MIGRATION_TARGET_MARKER
    info = path.stat()
    if path.is_symlink() or not S_ISREG(info.st_mode) or info.st_size > 65536:
        raise ValueError("migration target marker is invalid")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError("migration target marker is unreadable") from exc
    identity = read_instance_identity(root)
    if (not isinstance(raw, dict) or raw.get("schema") != "mcd-instance-migration-target-v1"
            or raw.get("state") != "in_progress" or raw.get("phase") != "target_tls_verified"
            or identity is None or raw.get("instance_uid") != identity["instance_uid"]
            or raw.get("instance_code") != identity["instance_code"]
            or not isinstance(raw.get("domains"), list) or not raw["domains"]
            or raw["domains"][0] != identity["primary_domain"]):
        raise ValueError("migration target is not verified for activation")
    return raw


def discoverable_migration_target(root: str | Path, *, include_verified: bool = False) -> bool:
    if not pending_migration_target(root):
        return True
    if include_verified:
        try:
            verified_migration_target(root)
            return True
        except (OSError, ValueError):
            pass
    return False


def activate_verified_migration_target(root: str | Path, expected: dict[str, Any]) -> None:
    """Retire the existing staging fence only after the inventory commit."""
    if verified_migration_target(root) != expected:
        raise ValueError("migration target changed before activation")
    (Path(root) / MIGRATION_TARGET_MARKER).unlink()


def adopt_mcc_instance_identity(config: Any, *, root: str, domain: str,
                                expected_legacy_uid: str, instance_uid: str,
                                instance_code: str, operation_id: str) -> dict[str, Any]:
    """Accept MCC registry metadata for one existing legacy inventory row.

    No UUID/code is generated, no installation is added, and no Mautic/task
    data is changed. Existing instance and maintenance profiles keep their
    meanings. Conflicting authoritative identities are never overwritten.
    """
    import os
    import tempfile
    from mcd_agent.inventory import InstanceInventory
    from mcd_agent.maintenance_mode import instance_dispatch_fence, _instance_maintenance_paths, _read_instance_maintenance
    from mcd_agent.migration_target_operation import atomic_marker_write
    result = {'schema': 'mcd-instance-identity-adoption-v1', 'status': 'error',
              'operation_id': operation_id, 'root': root, 'domain': domain,
              'previous_instance_uid': '', 'instance_uid': instance_uid,
              'instance_code': instance_code, 'changed': False, 'mutation_started': False,
              'neighbors_affected': False, 'profile_preserved': True, 'reason': ''}
    inventory = None
    snapshots = {}
    def reject(condition, code):
        if condition:
            raise ValueError(code)
    def restore():
        for path, (raw, mode) in snapshots.items():
            if raw is None:
                path.unlink(missing_ok=True)
                continue
            fd, name = tempfile.mkstemp(prefix='.' + path.name, dir=path.parent)
            try:
                os.fchmod(fd, mode)
                with os.fdopen(fd, 'wb') as stream:
                    stream.write(raw); stream.flush(); os.fsync(stream.fileno())
                os.replace(name, path)
            finally:
                Path(name).unlink(missing_ok=True)
    try:
        uid = validate_mcc_instance_uid(instance_uid)
        code = validate_instance_code(instance_code)
        old = validate_mcc_instance_uid(expected_legacy_uid)
        reject(not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', operation_id), 'instance_identity_adoption_operation_invalid')
        directory = Path(root)
        reject(not directory.is_absolute() or not directory.is_dir() or directory.is_symlink()
               or str(directory.resolve()) != root, 'instance_identity_adoption_root_invalid')
        reject(not domain or domain != domain.lower().rstrip('.'), 'instance_identity_adoption_domain_invalid')
        inventory = InstanceInventory(config.state_db_path)
        with instance_dispatch_fence(config, root, exclusive=True) as admitted, inventory._db_lock:
            reject(admitted is not True, "instance_identity_adoption_lock_unavailable")
            rows = inventory.list_all_instances()
            matches = [i for i in rows if i.root == root]
            reject(len(matches) != 1, 'instance_identity_adoption_inventory_ambiguous')
            inst = matches[0]
            result['previous_instance_uid'] = inst.instance_uid
            reject(inst.primary_domain != domain or inst.instance_uid not in {old, uid}, 'instance_identity_adoption_binding_mismatch')
            reject(any(i.root != root and i.instance_uid == uid for i in rows), 'instance_identity_adoption_uid_conflict')
            reject(bool(inst.instance_code) and (inst.instance_code != code or inst.instance_uid != uid), 'instance_identity_adoption_identity_conflict')
            marker_path = _marker_path(directory)
            reject(marker_path.is_symlink(), 'instance_identity_adoption_identity_conflict')
            marker = read_instance_identity(directory)
            reject(marker_path.exists() and marker is None, 'instance_identity_adoption_identity_conflict')
            reject(marker is not None and (marker['instance_uid'] != uid or marker['instance_code'] != code
                                          or marker['primary_domain'] != domain), 'instance_identity_adoption_identity_conflict')
            state_path = instance_state_path(directory)
            reject(state_path.is_symlink(), 'instance_identity_adoption_state_conflict')
            state = read_instance_state(directory)
            reject(state_path.exists() and state is None, 'instance_identity_adoption_state_conflict')
            if state:
                reject(state['instance_uid'] not in {'', old, uid}
                       or state['instance_code'] not in {'', code}
                       or state['primary_domain'] not in {'', domain}, 'instance_identity_adoption_state_conflict')
            gate_path, _ = _instance_maintenance_paths(config, root)
            gate = _read_instance_maintenance(config, root)
            reject(bool(gate) and (gate['instance_uid'] not in {old, uid} or gate['domain'] != domain), 'instance_identity_adoption_maintenance_conflict')
            changed = inst.instance_uid != uid or inst.instance_code != code or marker is None
            changed |= bool(state and (state['instance_uid'] != uid or state['instance_code'] != code))
            changed |= bool(gate and gate['instance_uid'] != uid)
            if not changed:
                result.update(status='ok')
                return result
            for path in (marker_path, state_path, gate_path):
                snapshots[path] = (path.read_bytes(), path.stat().st_mode & 0o777) if path.exists() else (None, 0o600)
            inventory.conn.execute('SAVEPOINT mcd_identity_adoption')
            try:
                result['mutation_started'] = True
                write_instance_identity(directory, instance_uid=uid, instance_code=code, primary_domain=domain)
                if state:
                    write_instance_state(directory, profile=state['profile'], instance_uid=uid,
                                         instance_code=code, primary_domain=domain,
                                         ownership_confirmed=state['ownership_confirmed'], cluster_id=state.get('cluster_id'))
                if gate:
                    atomic_marker_write(gate_path, {**gate, 'instance_uid': uid})
                cursor = inventory.conn.execute('UPDATE instances SET instance_uid=?, instance_code=? WHERE root=? AND instance_uid=?',
                                                (uid, code, root, inst.instance_uid))
                reject(cursor.rowcount != 1, 'instance_identity_adoption_inventory_changed')
                inventory.conn.execute('RELEASE SAVEPOINT mcd_identity_adoption')
            except Exception:
                try:
                    inventory.conn.execute('ROLLBACK TO SAVEPOINT mcd_identity_adoption')
                    inventory.conn.execute('RELEASE SAVEPOINT mcd_identity_adoption')
                    restore()
                    result['mutation_started'] = False
                except Exception:
                    result['mutation_started'] = None
                raise
            result.update(status='ok', changed=True)
            return result
    except Exception as exc:
        reason = str(exc)
        result['reason'] = reason if reason.startswith('instance_identity_adoption_') else 'instance_identity_adoption_failed'
        return result
    finally:
        if inventory is not None:
            inventory.close()


def rebind_received_instance_state(root: str | Path, *, instance_uid: str,
                                   instance_code: str, primary_domain: str) -> dict[str, Any] | None:
    """Rebind copied existing metadata without activating a staged target.

    Source and target have the same MCC identity. Only its local root changes;
    profile, ownership and cluster meanings remain unchanged. The migration
    staging marker continues to prevent discovery until verified activation.
    """
    root = Path(root)
    path = instance_state_path(root)
    if any(parent.is_symlink() for parent in (root / ".mcd", path.parent)):
        raise ValueError("migration_target_profile_invalid")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not S_ISREG(info.st_mode) or info.st_size > 65536:
        raise ValueError("migration_target_profile_invalid")
    try:
        with path.open("rb") as stream:
            encoded = stream.read(65537)
        if len(encoded) > 65536:
            raise ValueError("oversized profile")
        raw = json.loads(encoded)
        if not isinstance(raw, dict) or not isinstance(raw.get("root"), str) or not Path(raw["root"]).is_absolute():
            raise ValueError("source profile root missing")
        state = _validate_state_payload({**raw, "root": str(root)}, root)
    except (OSError, ValueError, UnicodeError) as exc:
        raise ValueError("migration_target_profile_invalid") from exc
    if (state["instance_uid"] != validate_mcc_instance_uid(instance_uid)
            or state["instance_code"] != validate_instance_code(instance_code)
            or state["primary_domain"] != _normalize_state_domain(primary_domain)):
        raise ValueError("migration_target_profile_binding_mismatch")
    return write_instance_state(root, profile=state["profile"], instance_uid=state["instance_uid"],
                                instance_code=state["instance_code"], primary_domain=state["primary_domain"],
                                ownership_confirmed=state["ownership_confirmed"], cluster_id=state["cluster_id"])
