"""Typed bindings for an MCC-built upgrade skeleton and core activation receipt.

MCC remains the authority for the selected skeleton.  MCD may fetch the exact
metadata and archive through the existing authenticated MCC transport, but it
never accepts a caller-selected URL or credentials.  Matching archive bytes
are reused from the existing custom cache without an artifact request.  The
older local-descriptor binder remains available for already-materialized
offline workflows.
"""
from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path
from pathlib import PurePosixPath
from typing import Any, Mapping
from urllib import error as urlerror
from urllib import request as urlrequest
from urllib.parse import urlsplit

from mcd_agent.state_db import connect_state_db


DESCRIPTOR_SCHEMA = "mcd-mautic-upgrade-skeleton-descriptor-v1"
CORE_RECEIPT_SCHEMA = "mcd-mautic-upgrade-core-receipt-v1"
_SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")
_SEMVER = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
_PHP_MINOR = re.compile(r"^[0-9]+\.[0-9]+$")
_IDENTITY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_MAX_DESCRIPTOR_BYTES = 512 * 1024
_MAX_MANIFEST_BYTES = 16 * 1024 * 1024
_MAX_ARTIFACT_BYTES = 1024 * 1024 * 1024
_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_SKELETON_PATH = "/agent/mautic-skeletons"
_DB_PHASE_ORDER = (
    "post_source_install", "before_asset_generation", "preflight_frontend_assets",
    "before_doctrine_migrations", "before_background_imports", "before_campaign_execution",
    "before_cache_warmup",
)


class UpgradeSkeletonError(ValueError):
    """A descriptor or receipt cannot be safely bound to an upgrade run."""


class _NoRedirect(urlrequest.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _sha256(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _regular_file(path_value: Any, code: str, *, maximum: int) -> tuple[Path, bytes]:
    if not isinstance(path_value, str) or not path_value or not Path(path_value).is_absolute():
        raise UpgradeSkeletonError(code)
    path = Path(path_value)
    try:
        if path.is_symlink() or path.resolve() != path or not path.is_file():
            raise UpgradeSkeletonError(code)
        size = path.stat().st_size
        if size < 1 or size > maximum:
            raise UpgradeSkeletonError(code)
        raw = path.read_bytes()
    except UpgradeSkeletonError:
        raise
    except OSError as exc:
        raise UpgradeSkeletonError(code) from exc
    return path, raw


def _digest(value: Any, code: str) -> str:
    if not isinstance(value, str) or not _SHA256.fullmatch(value):
        raise UpgradeSkeletonError(code)
    return value


def _strict_json(raw: bytes, code: str) -> dict[str, Any]:
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UpgradeSkeletonError(code) from exc
    if not isinstance(value, dict):
        raise UpgradeSkeletonError(code)
    return value


def _mcc_origin(config: Any) -> str:
    base = str(getattr(config, "mcc_url", "") or "").strip().rstrip("/")
    token = str(getattr(config, "mcc_token", "") or "").strip()
    if not base or not token:
        raise UpgradeSkeletonError("upgrade_skeleton_mcc_transport_required")
    try:
        parsed = urlsplit(base)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or parsed.query or parsed.fragment or parsed.port == 0):
            raise ValueError
    except (TypeError, ValueError):
        raise UpgradeSkeletonError("upgrade_skeleton_mcc_https_required") from None
    return base


def _https_url(value: object) -> bool:
    if not isinstance(value, str) or re.search(r"[\s\\\x00-\x1f\x7f]", value):
        return False
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return False
    return (parsed.scheme == "https" and bool(parsed.hostname) and port != 0
            and parsed.username is None and parsed.password is None and not parsed.fragment)


def _mcc_api_base(config: Any) -> str:
    base = _mcc_origin(config)
    return base if base.endswith("/api/v1") else base + "/api/v1"


def _same_origin(left: str, right: str) -> bool:
    a, b = urlsplit(left), urlsplit(right)
    return (a.scheme, a.hostname, a.port or 443) == (b.scheme, b.hostname, b.port or 443)


def _json_get(config: Any, url: str, *, opener: Any | None = None) -> dict[str, Any]:
    base = _mcc_api_base(config)
    if not _same_origin(base, url):
        raise UpgradeSkeletonError("upgrade_skeleton_origin_mismatch")
    req = urlrequest.Request(url, headers={
        "Authorization": "Bearer " + str(config.mcc_token),
        "Accept": "application/json",
    }, method="GET")
    open_url = opener or urlrequest.build_opener(_NoRedirect()).open
    try:
        with open_url(req, timeout=30) as response:
            raw = response.read(_MAX_RESPONSE_BYTES + 1)
    except (urlerror.HTTPError, urlerror.URLError, TimeoutError, OSError):
        raise UpgradeSkeletonError("upgrade_skeleton_metadata_unavailable") from None
    if len(raw) > _MAX_RESPONSE_BYTES:
        raise UpgradeSkeletonError("upgrade_skeleton_metadata_too_large")
    return _strict_json(raw, "upgrade_skeleton_metadata_invalid")


def _artifact_ref(value: Any, *, metadata_url: str, target: str, php_minor: str) -> dict[str, Any]:
    if not isinstance(value, Mapping) or set(value) != {"kind", "revision", "sha256", "media_type", "size_bytes", "download_url"}:
        raise UpgradeSkeletonError("upgrade_skeleton_artifact_invalid")
    digest = value.get("sha256")
    size = value.get("size_bytes")
    url = value.get("download_url")
    if (value.get("kind") != "mautic-skeleton" or not isinstance(digest, str)
            or not re.fullmatch(r"[a-f0-9]{64}", digest)
            or value.get("revision") != digest
            or type(size) is not int or not 0 < size <= _MAX_ARTIFACT_BYTES
            or value.get("media_type") != "application/gzip"
            or not isinstance(url, str) or not _https_url(url)
            or not _same_origin(metadata_url, url)):
        raise UpgradeSkeletonError("upgrade_skeleton_artifact_invalid")
    expected_path = f"/api/v1{_SKELETON_PATH}/{target}/{php_minor}/artifact/{digest}"
    parsed = urlsplit(url)
    if parsed.path != expected_path or parsed.query or parsed.fragment:
        raise UpgradeSkeletonError("upgrade_skeleton_artifact_binding_invalid")
    return {"kind": value["kind"], "revision": digest, "sha256": digest,
            "media_type": value["media_type"], "size_bytes": size, "download_url": url}


def _patch_bindings(value: Mapping[str, Any]) -> dict[str, list[dict[str, Any]]]:
    patched = value.get("patches")
    deferred = value.get("deferred_runtime_patches")
    if not isinstance(patched, list) or not isinstance(deferred, list) or len(patched) + len(deferred) > 64:
        raise UpgradeSkeletonError("upgrade_skeleton_patch_bindings_invalid")
    result = {"patched": [], "deferred": []}
    # A patch can occur in both projections: its file payload is already
    # present in the Skeleton while its database phase remains deferred.
    patched_seen: set[str] = set()
    deferred_seen: set[str] = set()
    for row in patched:
        if (not isinstance(row, Mapping) or set(row) != {"id", "payload_sha256", "status"}
                or not isinstance(row.get("id"), str)
                or not re.fullmatch(r"[A-Z0-9][A-Z0-9-]{2,95}", row["id"])
                or row["id"] in patched_seen or row.get("status") not in {"applied", "already"}
                or not isinstance(row.get("payload_sha256"), str)
                or not re.fullmatch(r"[a-f0-9]{64}", row["payload_sha256"])):
            raise UpgradeSkeletonError("upgrade_skeleton_patch_bindings_invalid")
        patched_seen.add(row["id"])
        result["patched"].append({"id": row["id"], "payload_sha256": row["payload_sha256"], "status": row["status"]})
    for row in deferred:
        if (not isinstance(row, Mapping) or set(row) != {"id", "phases"}
                or not isinstance(row.get("id"), str)
                or not re.fullmatch(r"[A-Z0-9][A-Z0-9-]{2,95}", row["id"])
                or row["id"] in deferred_seen or not isinstance(row.get("phases"), list)
                or not row["phases"] or len(row["phases"]) > 32
                or any(not isinstance(phase, str) or not _IDENTITY.fullmatch(phase) for phase in row["phases"])):
            raise UpgradeSkeletonError("upgrade_skeleton_patch_bindings_invalid")
        deferred_seen.add(row["id"])
        result["deferred"].append({"id": row["id"], "phases": list(row["phases"])})
    return result


def validate_skeleton_metadata(value: Mapping[str, Any], *, target: str, php_minor: str,
                               metadata_url: str) -> dict[str, Any]:
    """Validate the exact current MCC Skeleton response without selecting a target."""
    required = {"name", "artifact_id", "component_kind", "mautic_version", "build_php", "runtime_php",
                "runtime_match", "ready", "webroot", "compatibility", "artifact", "patch_catalog_revision",
                "patch_catalog_sha256", "patches", "deferred_runtime_patches"}
    if (not isinstance(value, Mapping) or not required.issubset(value)
            or value.get("component_kind") != "composer" or value.get("ready") is not True
            or value.get("mautic_version") != target or value.get("build_php") != php_minor
            or value.get("runtime_php") != php_minor or value.get("runtime_match") != "exact_build_php_minor"
            or value.get("webroot") != "docroot" or not isinstance(value.get("name"), str)
            or value.get("artifact_id") != value.get("name")):
        raise UpgradeSkeletonError("upgrade_skeleton_metadata_binding_invalid")
    compatibility = value.get("compatibility")
    lock = compatibility.get("composer_lock_sha256") if isinstance(compatibility, Mapping) else None
    if (not isinstance(compatibility, Mapping) or not isinstance(lock, str)
            or not re.fullmatch(r"[a-f0-9]{64}", lock)
            or compatibility.get("mautic_version") != target
            or compatibility.get("build_php") != php_minor
            or compatibility.get("runtime_php") != php_minor
            or compatibility.get("runtime_match") != "exact_build_php_minor"):
        raise UpgradeSkeletonError("upgrade_skeleton_compatibility_invalid")
    catalog_sha = value.get("patch_catalog_sha256")
    if (not isinstance(value.get("patch_catalog_revision"), str) or not value["patch_catalog_revision"]
            or not isinstance(catalog_sha, str) or not re.fullmatch(r"[a-f0-9]{64}", catalog_sha)):
        raise UpgradeSkeletonError("upgrade_skeleton_catalog_binding_invalid")
    artifact = _artifact_ref(value.get("artifact"), metadata_url=metadata_url, target=target, php_minor=php_minor)
    return {
        "skeleton_id": value["name"],
        "target_version": target,
        "install_type": "composer",
        "php_minor": php_minor,
        "webroot": "docroot",
        "composer_lock_sha256": lock,
        "catalog_revision": value["patch_catalog_revision"],
        "catalog_sha256": catalog_sha,
        "patch_bindings": _patch_bindings(value),
        "artifact": artifact,
    }


def _cached_artifact_path(config: Any, target: str, php_minor: str, digest: str) -> Path:
    root = Path(str(getattr(config, "custom_cache_dir", "") or ""))
    if not root.is_absolute() or root == Path("/") or root.is_symlink():
        raise UpgradeSkeletonError("upgrade_skeleton_cache_unavailable")
    directory = root / "mautic-upgrade-skeletons" / target / ("php" + php_minor)
    if directory.exists() and directory.is_symlink():
        raise UpgradeSkeletonError("upgrade_skeleton_cache_unavailable")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return directory / (digest + ".tar.gz")


def project_deferred_database_plan(config: Any, metadata: Mapping[str, Any]) -> dict[str, Any]:
    """Project exact catalog migrations once per deferred record.

    The Skeleton response names records and their lifecycle phases, while the
    immutable patch catalog owns the FQCN/source-path declarations.  Joining
    both documents here prevents a scenario from guessing a migration and
    prevents the same deferred record from being replayed at every legacy
    checkpoint.  A record without an explicit declaration is a hard blocker.
    """
    from mcd_agent.mautic_patch_public_catalog import fetch_catalog, select_records

    bindings = metadata.get("patch_bindings")
    deferred = bindings.get("deferred") if isinstance(bindings, Mapping) else None
    if not isinstance(deferred, list):
        raise UpgradeSkeletonError("upgrade_skeleton_deferred_bindings_invalid")
    if not deferred:
        return {"schema": "mcd-mautic-upgrade-deferred-db-plan-v1", "records": [],
                "phase_records": {}, "migrations": []}
    ids = [row["id"] for row in deferred]
    catalog = fetch_catalog(config, expected_sha256=metadata["catalog_sha256"])
    records = select_records(catalog, version=metadata["target_version"], install_type="composer", patch_ids=ids)
    by_id = {row["id"]: row for row in records}
    if set(by_id) != set(ids) or len(by_id) != len(ids):
        raise UpgradeSkeletonError("upgrade_skeleton_deferred_catalog_binding_invalid")
    phase_records: dict[str, list[str]] = {}
    projected: list[dict[str, Any]] = []
    migrations: list[dict[str, Any]] = []
    seen_fqcn: set[str] = set()
    for binding in deferred:
        record = by_id[binding["id"]]
        declared_phases = binding["phases"]
        if set(declared_phases) != set(record.get("phases") or []):
            raise UpgradeSkeletonError("upgrade_skeleton_deferred_phase_binding_invalid")
        declarations = record.get("doctrine_migrations")
        if not isinstance(declarations, list) or not declarations:
            raise UpgradeSkeletonError("upgrade_skeleton_deferred_migration_authority_missing")
        canonical_phase = next((phase for phase in _DB_PHASE_ORDER if phase in declared_phases), None)
        if canonical_phase is None:
            raise UpgradeSkeletonError("upgrade_skeleton_deferred_phase_invalid")
        phase_records.setdefault(canonical_phase, []).append(record["id"])
        projected_rows: list[dict[str, str]] = []
        for declaration in declarations:
            if (not isinstance(declaration, Mapping)
                    or not isinstance(declaration.get("fqcn"), str)
                    or not isinstance(declaration.get("source_path"), str)
                    or declaration["fqcn"] in seen_fqcn):
                raise UpgradeSkeletonError("upgrade_skeleton_deferred_migration_authority_invalid")
            seen_fqcn.add(declaration["fqcn"])
            row = {"fqcn": declaration["fqcn"], "source_path": declaration["source_path"],
                   "patch_id": record["id"], "phase": canonical_phase}
            projected_rows.append({"fqcn": declaration["fqcn"], "source_path": declaration["source_path"]})
            migrations.append(row)
        projected.append({"id": record["id"], "phase": canonical_phase, "migrations": projected_rows})
    order = {phase: index for index, phase in enumerate(_DB_PHASE_ORDER)}
    for values in phase_records.values():
        values.sort(key=lambda item: (by_id[item].get("phase_order", 0), item))
    projected.sort(key=lambda row: (order[row["phase"]], by_id[row["id"]].get("phase_order", 0), row["id"]))
    migrations.sort(key=lambda row: (order[row["phase"]], by_id[row["patch_id"]].get("phase_order", 0), row["fqcn"]))
    return {
        "schema": "mcd-mautic-upgrade-deferred-db-plan-v1",
        "catalog_revision": catalog["revision"],
        "catalog_sha256": catalog["sha256"],
        "target_version": metadata["target_version"],
        "records": projected,
        "phase_records": phase_records,
        "migrations": migrations,
    }


def _download_artifact(config: Any, artifact: Mapping[str, Any], destination: Path,
                       *, opener: Any | None = None) -> bool:
    if destination.is_file() and not destination.is_symlink():
        with destination.open("rb") as stream:
            if destination.stat().st_size == artifact["size_bytes"] and hashlib.file_digest(stream, "sha256").hexdigest() == artifact["sha256"]:
                return False
    req = urlrequest.Request(artifact["download_url"], headers={
        "Authorization": "Bearer " + str(config.mcc_token),
        "Accept": "application/gzip",
    }, method="GET")
    open_url = opener or urlrequest.build_opener(_NoRedirect()).open
    temporary = None
    try:
        with open_url(req, timeout=120) as response:
            temporary = tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".skeleton-", delete=False)
            digest = hashlib.sha256()
            size = 0
            with temporary:
                while True:
                    block = response.read(1024 * 1024)
                    if not block:
                        break
                    size += len(block)
                    if size > artifact["size_bytes"]:
                        raise UpgradeSkeletonError("upgrade_skeleton_artifact_size_mismatch")
                    temporary.write(block)
                    digest.update(block)
                temporary.flush()
                os.fsync(temporary.fileno())
            if size != artifact["size_bytes"] or digest.hexdigest() != artifact["sha256"]:
                raise UpgradeSkeletonError("upgrade_skeleton_artifact_integrity_invalid")
        os.chmod(temporary.name, 0o644)
        os.replace(temporary.name, destination)
        return True
    except UpgradeSkeletonError:
        if temporary is not None:
            Path(temporary.name).unlink(missing_ok=True)
        raise
    except (urlerror.HTTPError, urlerror.URLError, TimeoutError, OSError):
        if temporary is not None:
            Path(temporary.name).unlink(missing_ok=True)
        raise UpgradeSkeletonError("upgrade_skeleton_artifact_unavailable") from None


def _archive_projection(path: Path, *, target_version: str, php_minor: str) -> dict[str, Any]:
    """Derive a stable, content-addressed file projection from the verified archive.

    MCC currently supplies the authoritative archive digest but not a separate
    file manifest.  The projection is computed only after the archive bytes
    have passed that digest check; it is not a second source of authority.
    Paths, sizes, and content digests are canonicalized so the core receipt
    can bind the later database phase to exactly the archive MCD prepared.
    """
    files: list[dict[str, Any]] = []
    members_by_name: dict[str, tarfile.TarInfo] = {}
    seen: set[str] = set()
    try:
        with tarfile.open(path, mode="r:gz") as archive:
            for member in archive.getmembers():
                name = str(member.name or "").replace("\\", "/").rstrip("/")
                if not name or name == ".":
                    continue
                relative = PurePosixPath(name)
                if (relative.is_absolute() or any(part in {"", ".", ".."} for part in relative.parts)
                        or name.startswith("./") or name in seen):
                    raise UpgradeSkeletonError("upgrade_skeleton_archive_path_invalid")
                members_by_name[name] = member
                seen.add(name)
                if member.isdir():
                    continue
                if member.issym():
                    target = str(member.linkname or "").replace("\\", "/")
                    if (not target or target.startswith("/") or "\x00" in target
                            or any(part == "" for part in PurePosixPath(target).parts)):
                        raise UpgradeSkeletonError("upgrade_skeleton_archive_symlink_invalid")
                    resolved = posixpath.normpath(posixpath.join(posixpath.dirname(name), target))
                    if resolved == "." or resolved == ".." or resolved.startswith("../"):
                        raise UpgradeSkeletonError("upgrade_skeleton_archive_symlink_escape")
                    files.append({"path": name, "type": "symlink", "target": resolved})
                    continue
                if member.islnk() or not member.isfile() or member.type not in {tarfile.REGTYPE, tarfile.AREGTYPE}:
                    raise UpgradeSkeletonError("upgrade_skeleton_archive_special_file")
                stream = archive.extractfile(member)
                if stream is None:
                    raise UpgradeSkeletonError("upgrade_skeleton_archive_file_unavailable")
                digest = hashlib.sha256()
                size = 0
                with stream:
                    while True:
                        block = stream.read(1024 * 1024)
                        if not block:
                            break
                        size += len(block)
                        digest.update(block)
                if size != member.size:
                    raise UpgradeSkeletonError("upgrade_skeleton_archive_file_size_mismatch")
                files.append({"path": name, "type": "file", "size_bytes": size, "sha256": digest.hexdigest()})
            member_names = set(members_by_name)
            for row in files:
                if row["type"] != "symlink":
                    continue
                target = row["target"]
                if target not in member_names and not any(item.startswith(target + "/") for item in member_names):
                    raise UpgradeSkeletonError("upgrade_skeleton_archive_symlink_target_missing")
    except UpgradeSkeletonError:
        raise
    except (OSError, tarfile.TarError):
        raise UpgradeSkeletonError("upgrade_skeleton_archive_invalid") from None
    if not files:
        raise UpgradeSkeletonError("upgrade_skeleton_archive_file_set_empty")
    files.sort(key=lambda row: row["path"])
    file_set_raw = (json.dumps(files, sort_keys=True, ensure_ascii=True, separators=(",", ":")) + "\n").encode()
    file_set_sha = _sha256(file_set_raw).removeprefix("sha256:")
    manifest = {
        "schema": "mcd-mautic-upgrade-skeleton-derived-manifest-v1",
        "target_version": target_version,
        "install_type": "composer",
        "php_minor": php_minor,
        "file_set_sha256": file_set_sha,
        "files": files,
    }
    manifest_raw = (json.dumps(manifest, sort_keys=True, ensure_ascii=True, separators=(",", ":")) + "\n").encode()
    return {"manifest_sha256": _sha256(manifest_raw).removeprefix("sha256:"),
            "file_set_sha256": file_set_sha, "file_count": len(files)}


def fetch_skeleton(config: Any, *, target_version: str, php_minor: str, instance_uid: str,
                   run_id: str, application_root: str, opener: Any | None = None) -> dict[str, Any]:
    """Fetch and bind one MCC-selected Composer Skeleton to an active run."""
    from mcd_agent.mautic_upgrade_runtime import active_context, operation_key

    context = active_context(config, instance_uid, run_id)
    if not isinstance(context, Mapping) or context.get("root") != application_root or context.get("target_version") != target_version:
        raise UpgradeSkeletonError("upgrade_skeleton_active_run_binding_mismatch")
    if not _SEMVER.fullmatch(target_version) or not _PHP_MINOR.fullmatch(php_minor):
        raise UpgradeSkeletonError("upgrade_skeleton_target_or_php_invalid")
    base = _mcc_api_base(config)
    metadata_url = f"{base}{_SKELETON_PATH}/{target_version}/{php_minor}"
    raw = _json_get(config, metadata_url, opener=opener)
    metadata = validate_skeleton_metadata(raw, target=target_version, php_minor=php_minor, metadata_url=metadata_url)
    metadata["deferred_database_plan"] = project_deferred_database_plan(config, metadata)
    artifact_path = _cached_artifact_path(config, target_version, php_minor, metadata["artifact"]["sha256"])
    downloaded = _download_artifact(config, metadata["artifact"], artifact_path, opener=opener)
    projection = _archive_projection(artifact_path, target_version=target_version, php_minor=php_minor)
    receipt = {
        "schema": "mcd-mautic-upgrade-skeleton-fetch-v1",
        "status": "prepared",
        "instance_uid": instance_uid,
        "run_id": run_id,
        "application_root": application_root,
        "target_version": target_version,
        "install_type": "composer",
        "php_minor": php_minor,
        "skeleton_id": metadata["skeleton_id"],
        "catalog_revision": metadata["catalog_revision"],
        "catalog_sha256": metadata["catalog_sha256"],
        "composer_lock_sha256": metadata["composer_lock_sha256"],
        "manifest_sha256": projection["manifest_sha256"],
        "file_set_sha256": projection["file_set_sha256"],
        "file_count": projection["file_count"],
        "patch_bindings": metadata["patch_bindings"],
        "deferred_database_plan": metadata["deferred_database_plan"],
        "artifact": {**metadata["artifact"], "path": str(artifact_path)},
        "artifact_downloaded": downloaded,
        "metadata_url": metadata_url,
        "verified_at": int(time.time()),
    }
    conn = connect_state_db(config.state_db_path)
    try:
        with conn:
            row = conn.execute("SELECT payload_json FROM runtime_sync WHERE key=?", (operation_key(run_id),)).fetchone()
            if not row:
                raise UpgradeSkeletonError("upgrade_skeleton_active_run_missing")
            payload = json.loads(row[0])
            if (not isinstance(payload, dict) or payload.get("phase") != "started"
                    or payload.get("operation_id") != run_id or payload.get("instance_uid") != instance_uid):
                raise UpgradeSkeletonError("upgrade_skeleton_active_run_binding_mismatch")
            payload["upgrade_skeleton"] = receipt
            conn.execute("UPDATE runtime_sync SET payload_json=?,updated_at=? WHERE key=?",
                         (json.dumps(payload, sort_keys=True, separators=(",", ":")), time.time(), operation_key(run_id)))
    finally:
        conn.close()
    return receipt


def observed_php_minor(config: Any, instance_uid: str) -> str:
    """Resolve the selected instance's actual PHP minor without caller input."""
    from mcd_agent.mautic_local_context import load_cached_install
    install = load_cached_install(config, instance_uid=instance_uid)
    php_bin = str(getattr(install, "runtime_php_bin", "") or getattr(config, "php_bin", "") or "").strip()
    if not php_bin or not Path(php_bin).is_absolute() or not Path(php_bin).is_file():
        raise UpgradeSkeletonError("upgrade_skeleton_php_runtime_unavailable")
    try:
        result = subprocess.run([php_bin, "-r", "echo PHP_MAJOR_VERSION.'.'.PHP_MINOR_VERSION;"],
                                capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        raise UpgradeSkeletonError("upgrade_skeleton_php_runtime_unavailable") from None
    value = (result.stdout or "").strip()
    if result.returncode or not _PHP_MINOR.fullmatch(value):
        raise UpgradeSkeletonError("upgrade_skeleton_php_runtime_unavailable")
    return value


def _verify_file_ref(value: Any, *, code: str, maximum: int,
                     allow_file_set: bool = False) -> tuple[Path, str]:
    allowed = {"path", "sha256", "size_bytes"}
    if allow_file_set:
        allowed.add("file_set_sha256")
    if not isinstance(value, Mapping) or set(value) not in ({"path", "sha256", "size_bytes"}, allowed):
        raise UpgradeSkeletonError(code)
    path, raw = _regular_file(value["path"], code, maximum=maximum)
    expected = _digest(value["sha256"], code)
    if type(value["size_bytes"]) is not int or value["size_bytes"] != len(raw) or _sha256(raw) != expected:
        raise UpgradeSkeletonError(code)
    return path, expected


def _canonical_descriptor(value: Mapping[str, Any]) -> dict[str, Any]:
    required = {
        "schema", "skeleton_id", "instance_uid", "run_id", "application_root",
        "target_version", "install_type", "php_minor", "approved_plan_sha256",
        "catalog_sha256", "composer_lock_sha256", "patch_bindings", "artifact", "manifest",
    }
    if set(value) != required or value.get("schema") != DESCRIPTOR_SCHEMA:
        raise UpgradeSkeletonError("upgrade_skeleton_descriptor_fields_invalid")
    for key in ("skeleton_id", "instance_uid", "run_id"):
        if not isinstance(value.get(key), str) or not _IDENTITY.fullmatch(value[key]):
            raise UpgradeSkeletonError("upgrade_skeleton_descriptor_identity_invalid")
    root = value.get("application_root")
    if not isinstance(root, str) or not Path(root).is_absolute() or Path(root).is_symlink() or Path(root) == Path("/"):
        raise UpgradeSkeletonError("upgrade_skeleton_descriptor_root_invalid")
    if not _SEMVER.fullmatch(str(value.get("target_version") or "")):
        raise UpgradeSkeletonError("upgrade_skeleton_descriptor_target_invalid")
    if value.get("install_type") not in {"composer", "zip"}:
        raise UpgradeSkeletonError("upgrade_skeleton_descriptor_install_type_invalid")
    if not _PHP_MINOR.fullmatch(str(value.get("php_minor") or "")):
        raise UpgradeSkeletonError("upgrade_skeleton_descriptor_php_minor_invalid")
    approved = _digest(value.get("approved_plan_sha256"), "upgrade_skeleton_descriptor_plan_invalid")
    catalog_sha = _digest(value.get("catalog_sha256"), "upgrade_skeleton_descriptor_catalog_invalid")
    lock_sha = value.get("composer_lock_sha256")
    if value.get("install_type") == "composer":
        lock_sha = _digest(lock_sha, "upgrade_skeleton_descriptor_composer_lock_invalid")
    elif lock_sha is not None:
        raise UpgradeSkeletonError("upgrade_skeleton_descriptor_composer_lock_invalid")
    bindings = value.get("patch_bindings")
    if not isinstance(bindings, Mapping) or set(bindings) != {"patched", "deferred"}:
        raise UpgradeSkeletonError("upgrade_skeleton_descriptor_patch_bindings_invalid")
    normalized_bindings = {"patched": [], "deferred": []}
    patched_ids = set()
    deferred_ids = set()
    patched = bindings.get("patched")
    deferred = bindings.get("deferred")
    if not isinstance(patched, list) or not isinstance(deferred, list) or len(patched) + len(deferred) > 32:
        raise UpgradeSkeletonError("upgrade_skeleton_descriptor_patch_bindings_invalid")
    for binding in patched:
        if not isinstance(binding, Mapping) or set(binding) != {"id", "payload_sha256", "status"}:
            raise UpgradeSkeletonError("upgrade_skeleton_descriptor_patch_binding_invalid")
        patch_id = binding.get("id")
        if (not isinstance(patch_id, str) or not re.fullmatch(r"[A-Z0-9][A-Z0-9-]{2,95}", patch_id)
                or patch_id in patched_ids or binding.get("status") not in {"patched", "applied", "already"}):
            raise UpgradeSkeletonError("upgrade_skeleton_descriptor_patch_binding_invalid")
        patched_ids.add(patch_id)
        normalized_bindings["patched"].append({
            "id": patch_id,
            "payload_sha256": _digest(binding.get("payload_sha256"), "upgrade_skeleton_descriptor_patch_binding_invalid"),
            "status": binding["status"],
        })
    for binding in deferred:
        if not isinstance(binding, Mapping) or set(binding) != {"id", "phases"}:
            raise UpgradeSkeletonError("upgrade_skeleton_descriptor_patch_binding_invalid")
        patch_id = binding.get("id")
        phases = binding.get("phases")
        if (not isinstance(patch_id, str) or not re.fullmatch(r"[A-Z0-9][A-Z0-9-]{2,95}", patch_id)
                or patch_id in deferred_ids or not isinstance(phases, list) or not phases
                or len(phases) > 16 or any(not isinstance(phase, str) or not _IDENTITY.fullmatch(phase) for phase in phases)):
            raise UpgradeSkeletonError("upgrade_skeleton_descriptor_patch_binding_invalid")
        deferred_ids.add(patch_id)
        normalized_bindings["deferred"].append({"id": patch_id, "phases": list(phases)})
    artifact_path, artifact_sha = _verify_file_ref(value.get("artifact"), code="upgrade_skeleton_descriptor_artifact_invalid", maximum=_MAX_ARTIFACT_BYTES)
    manifest_path, manifest_sha = _verify_file_ref(
        value.get("manifest"), code="upgrade_skeleton_descriptor_manifest_invalid",
        maximum=_MAX_MANIFEST_BYTES, allow_file_set=True)
    manifest = _strict_json(manifest_path.read_bytes(), "upgrade_skeleton_descriptor_manifest_json_invalid")
    expected_manifest = {"schema", "target_version", "install_type", "php_minor", "file_set_sha256"}
    if set(manifest) != expected_manifest or manifest["schema"] != "mcd-mautic-upgrade-skeleton-manifest-v1":
        raise UpgradeSkeletonError("upgrade_skeleton_descriptor_manifest_schema_invalid")
    if (manifest["target_version"] != value["target_version"]
            or manifest["install_type"] != value["install_type"]
            or manifest["php_minor"] != value["php_minor"]):
        raise UpgradeSkeletonError("upgrade_skeleton_descriptor_manifest_binding_invalid")
    file_set_sha = _digest(manifest["file_set_sha256"], "upgrade_skeleton_descriptor_file_set_invalid")
    if value["manifest"].get("file_set_sha256") not in (None, file_set_sha):
        raise UpgradeSkeletonError("upgrade_skeleton_descriptor_file_set_binding_invalid")
    return {
        "schema": DESCRIPTOR_SCHEMA,
        "skeleton_id": value["skeleton_id"],
        "instance_uid": value["instance_uid"],
        "run_id": value["run_id"],
        "application_root": root,
        "target_version": value["target_version"],
        "install_type": value["install_type"],
        "php_minor": value["php_minor"],
        "approved_plan_sha256": approved,
        "catalog_sha256": catalog_sha,
        "composer_lock_sha256": lock_sha,
        "patch_bindings": normalized_bindings,
        "artifact": {"path": str(artifact_path), "sha256": artifact_sha, "size_bytes": artifact_path.stat().st_size},
        "manifest": {"path": str(manifest_path), "sha256": manifest_sha, "size_bytes": manifest_path.stat().st_size, "file_set_sha256": file_set_sha},
    }


def load_descriptor(path_value: str, *, expected_sha256: str = "", observed_php_minor: str = "") -> dict[str, Any]:
    path, raw = _regular_file(path_value, "upgrade_skeleton_descriptor_file_invalid", maximum=_MAX_DESCRIPTOR_BYTES)
    if expected_sha256:
        expected = _digest(expected_sha256, "upgrade_skeleton_descriptor_file_sha_invalid")
        if _sha256(raw) != expected:
            raise UpgradeSkeletonError("upgrade_skeleton_descriptor_file_sha_mismatch")
    value = _strict_json(raw, "upgrade_skeleton_descriptor_json_invalid")
    normalized = _canonical_descriptor(value)
    if observed_php_minor and normalized["php_minor"] != observed_php_minor:
        raise UpgradeSkeletonError("upgrade_skeleton_descriptor_php_minor_mismatch")
    normalized["descriptor_path"] = str(path)
    normalized["descriptor_sha256"] = _sha256(raw)
    return normalized


def core_receipt(value: Mapping[str, Any]) -> dict[str, Any]:
    required = {
        "schema", "status", "instance_uid", "run_id", "application_root", "source_version",
        "target_version", "artifact_sha256", "manifest_sha256", "file_set_sha256",
        "activation_receipt_sha256",
    }
    optional = {
        "receipt_path", "receipt_sha256", "catalog_sha256", "composer_lock_sha256",
        "skeleton_artifact_sha256",
    }
    if (not isinstance(value, Mapping) or not set(value).issubset(required | optional)
            or not required.issubset(value) or value.get("schema") != CORE_RECEIPT_SCHEMA
            or value.get("status") != "success"):
        raise UpgradeSkeletonError("upgrade_core_receipt_invalid")
    for key in ("instance_uid", "run_id"):
        if not isinstance(value.get(key), str) or not _IDENTITY.fullmatch(value[key]):
            raise UpgradeSkeletonError("upgrade_core_receipt_identity_invalid")
    if not isinstance(value.get("application_root"), str) or not Path(value["application_root"]).is_absolute():
        raise UpgradeSkeletonError("upgrade_core_receipt_root_invalid")
    for key in ("source_version", "target_version"):
        if not _SEMVER.fullmatch(str(value.get(key) or "")):
            raise UpgradeSkeletonError("upgrade_core_receipt_version_invalid")
    for key in ("artifact_sha256", "manifest_sha256", "file_set_sha256", "activation_receipt_sha256"):
        _digest(value.get(key), "upgrade_core_receipt_digest_invalid")
    if "receipt_sha256" in value:
        _digest(value["receipt_sha256"], "upgrade_core_receipt_digest_invalid")
    for key in ("catalog_sha256", "composer_lock_sha256", "skeleton_artifact_sha256"):
        if key in value:
            _digest(value[key], "upgrade_core_receipt_digest_invalid")
    return dict(value)


def load_core_receipt(path_value: str, *, expected_run_id: str, expected_instance_uid: str,
                      expected_root: str, expected_target: str) -> dict[str, Any]:
    _path, raw = _regular_file(path_value, "upgrade_core_receipt_file_invalid", maximum=_MAX_DESCRIPTOR_BYTES)
    receipt = core_receipt(_strict_json(raw, "upgrade_core_receipt_json_invalid"))
    if (receipt["run_id"] != expected_run_id or receipt["instance_uid"] != expected_instance_uid
            or receipt["application_root"] != expected_root or receipt["target_version"] != expected_target):
        raise UpgradeSkeletonError("upgrade_core_receipt_binding_mismatch")
    receipt["receipt_path"] = str(_path)
    receipt["receipt_sha256"] = _sha256(raw)
    return receipt


def validate_core_receipt_against_skeleton(core: Mapping[str, Any], skeleton: Mapping[str, Any]) -> None:
    """Bind the post-core receipt to the exact prepared Skeleton authority.

    The core receipt is an input to the later database-only phase, so it may
    not select a different archive, catalog, or Composer lock than the
    already prepared active run.  ``artifact_sha256`` remains the historical
    core field; the explicit ``skeleton_artifact_sha256`` alias is accepted
    for producers that distinguish the two artifact roles.
    """
    if not isinstance(skeleton, Mapping) or skeleton.get("status") not in {"prepared", "verified"}:
        raise UpgradeSkeletonError("upgrade_skeleton_not_bound")
    if (core.get("instance_uid") != skeleton.get("instance_uid")
            or core.get("run_id") != skeleton.get("run_id")
            or core.get("application_root") != skeleton.get("application_root")
            or core.get("target_version") != skeleton.get("target_version")):
        raise UpgradeSkeletonError("upgrade_core_receipt_skeleton_binding_mismatch")

    def plain_digest(value: Any, code: str) -> str:
        normalized = _digest(value, code)
        return normalized.removeprefix("sha256:")

    artifact = skeleton.get("artifact")
    if not isinstance(artifact, Mapping) or not re.fullmatch(r"[a-f0-9]{64}", str(artifact.get("sha256", ""))):
        raise UpgradeSkeletonError("upgrade_skeleton_artifact_binding_invalid")
    core_artifact = core.get("skeleton_artifact_sha256", core.get("artifact_sha256"))
    if plain_digest(core_artifact, "upgrade_core_receipt_skeleton_artifact_invalid") != artifact["sha256"]:
        raise UpgradeSkeletonError("upgrade_core_receipt_skeleton_artifact_mismatch")

    for core_key, skeleton_key in (("catalog_sha256", "catalog_sha256"),
                                   ("composer_lock_sha256", "composer_lock_sha256"),
                                   ("manifest_sha256", "manifest_sha256"),
                                   ("file_set_sha256", "file_set_sha256")):
        expected = skeleton.get(skeleton_key)
        if not isinstance(expected, str) or not re.fullmatch(r"[a-f0-9]{64}", expected):
            raise UpgradeSkeletonError("upgrade_skeleton_binding_invalid")
        if core_key not in core:
            raise UpgradeSkeletonError("upgrade_core_receipt_skeleton_binding_incomplete")
        if plain_digest(core[core_key], "upgrade_core_receipt_skeleton_binding_invalid") != expected:
            raise UpgradeSkeletonError("upgrade_core_receipt_skeleton_binding_mismatch")


def deferred_phase_record_ids(skeleton: Mapping[str, Any], *, phase: str) -> list[str]:
    """Return the one authoritative deferred-record projection for ``phase``."""
    plan = skeleton.get("deferred_database_plan")
    if (not isinstance(plan, Mapping)
            or plan.get("schema") != "mcd-mautic-upgrade-deferred-db-plan-v1"
            or plan.get("target_version") != skeleton.get("target_version")
            or plan.get("catalog_sha256") != skeleton.get("catalog_sha256")):
        raise UpgradeSkeletonError("upgrade_skeleton_deferred_plan_invalid")
    phase_records = plan.get("phase_records")
    records = plan.get("records")
    if not isinstance(phase_records, Mapping) or not isinstance(records, list):
        raise UpgradeSkeletonError("upgrade_skeleton_deferred_plan_invalid")
    ids = phase_records.get(phase, [])
    if not isinstance(ids, list) or any(not isinstance(item, str) for item in ids):
        raise UpgradeSkeletonError("upgrade_skeleton_deferred_phase_records_invalid")
    record_ids = {row.get("id") for row in records if isinstance(row, Mapping)}
    deferred_ids = {row.get("id") for row in skeleton.get("patch_bindings", {}).get("deferred", [])
                    if isinstance(row, Mapping)}
    if (len(ids) != len(set(ids)) or not set(ids).issubset(record_ids)
            or not set(ids).issubset(deferred_ids)):
        raise UpgradeSkeletonError("upgrade_skeleton_deferred_phase_records_invalid")
    return list(ids)


def bind_descriptor(config: Any, *, instance_uid: str, run_id: str, descriptor_path: str,
                    descriptor_sha256: str, observed_php_minor: str) -> dict[str, Any]:
    from mcd_agent.mautic_upgrade_runtime import active_context, operation_key

    context = active_context(config, instance_uid, run_id)
    if not isinstance(context, Mapping):
        raise UpgradeSkeletonError("upgrade_skeleton_active_run_required")
    descriptor = load_descriptor(descriptor_path, expected_sha256=descriptor_sha256,
                                 observed_php_minor=observed_php_minor)
    if (descriptor["instance_uid"] != instance_uid or descriptor["run_id"] != run_id
            or descriptor["application_root"] != context.get("root")
            or descriptor["target_version"] != context.get("target_version")):
        raise UpgradeSkeletonError("upgrade_skeleton_active_run_binding_mismatch")
    receipt = {
        "schema": "mcd-mautic-upgrade-skeleton-binding-v1",
        "status": "verified",
        "instance_uid": instance_uid,
        "run_id": run_id,
        "target_version": descriptor["target_version"],
        "application_root": descriptor["application_root"],
        "skeleton_id": descriptor["skeleton_id"],
        "php_minor": descriptor["php_minor"],
        "approved_plan_sha256": descriptor["approved_plan_sha256"],
        "catalog_sha256": descriptor["catalog_sha256"],
        "composer_lock_sha256": descriptor["composer_lock_sha256"],
        "patch_bindings": descriptor["patch_bindings"],
        "descriptor_sha256": descriptor["descriptor_sha256"],
        "artifact_sha256": descriptor["artifact"]["sha256"],
        "manifest_sha256": descriptor["manifest"]["sha256"],
        "file_set_sha256": descriptor["manifest"]["file_set_sha256"],
        "verified_at": int(time.time()),
    }
    conn = connect_state_db(config.state_db_path)
    try:
        with conn:
            row = conn.execute("SELECT payload_json FROM runtime_sync WHERE key=?", (operation_key(run_id),)).fetchone()
            if not row:
                raise UpgradeSkeletonError("upgrade_skeleton_active_run_missing")
            payload = json.loads(row[0])
            if (not isinstance(payload, dict) or payload.get("phase") != "started"
                    or payload.get("operation_id") != run_id or payload.get("instance_uid") != instance_uid):
                raise UpgradeSkeletonError("upgrade_skeleton_active_run_binding_mismatch")
            payload["upgrade_skeleton"] = receipt
            conn.execute("UPDATE runtime_sync SET payload_json=?,updated_at=? WHERE key=?",
                         (json.dumps(payload, sort_keys=True, separators=(",", ":")), time.time(), operation_key(run_id)))
    finally:
        conn.close()
    return receipt


def bound_descriptor(config: Any, *, instance_uid: str, run_id: str) -> dict[str, Any]:
    from mcd_agent.mautic_upgrade_runtime import active_context, operation_key

    if not isinstance(active_context(config, instance_uid, run_id), Mapping):
        raise UpgradeSkeletonError("upgrade_skeleton_active_run_required")
    conn = connect_state_db(config.state_db_path)
    try:
        row = conn.execute("SELECT payload_json FROM runtime_sync WHERE key=?", (operation_key(run_id),)).fetchone()
    finally:
        conn.close()
    if not row:
        raise UpgradeSkeletonError("upgrade_skeleton_active_run_missing")
    try:
        payload = json.loads(row[0])
    except (TypeError, ValueError) as exc:
        raise UpgradeSkeletonError("upgrade_skeleton_active_run_invalid") from exc
    receipt = payload.get("upgrade_skeleton") if isinstance(payload, dict) else None
    if not isinstance(receipt, dict) or receipt.get("status") not in {"verified", "prepared"}:
        raise UpgradeSkeletonError("upgrade_skeleton_not_bound")
    if receipt.get("instance_uid") != instance_uid or receipt.get("run_id") != run_id:
        raise UpgradeSkeletonError("upgrade_skeleton_binding_mismatch")
    return receipt
