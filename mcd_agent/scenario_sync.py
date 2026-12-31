"""Consume the corporate MCC scenario catalog through the normal state push.

MCC owns publication. MCD owns local applicability, authenticated retrieval,
integrity verification, local activation and execution.  This module only
handles the durable runtime catalog; it never executes a scenario.
"""

from __future__ import annotations

import fcntl
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import tempfile
from typing import Any, Mapping
from urllib.parse import quote, urlsplit
from urllib import request
from urllib.error import HTTPError, URLError

from json import JSONDecodeError

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from mcd_agent.mcc_transport import mcc_request


REGISTERED_CAPABILITY = "registered-instance-scenario-sync-v1"
MIGRATION_SCENARIO = "mcc-instance-migration-os-wrapper"
_REGISTERED_SCENARIOS = {"mautic-upgrade", "mautic-delete", MIGRATION_SCENARIO}
SYNC_SCHEMA = "mcc-mcd-scenario-sync-v1"
RUNTIME_SCHEMA = "mcc-mcd-scenario-runtime-v1"
CONTRACT_VERSION = "1.0"
RUNTIME_DIRECTORY = "scenario"
MAX_PACKAGE_BYTES = 16 * 1024 * 1024
_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_VERSION_RE = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
_FILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")


class ScenarioSyncError(ValueError):
    """A bounded, secret-free scenario synchronization failure."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = str(code)


def _canonical(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _sha256(value: bytes, *, prefixed: bool = False) -> str:
    digest = hashlib.sha256(value).hexdigest()
    return "sha256:" + digest if prefixed else digest


def _raw_sha(value: object) -> str:
    raw = str(value or "").strip().lower()
    if raw.startswith("sha256:"):
        raw = raw[7:]
    if not _SHA_RE.fullmatch(raw):
        raise ScenarioSyncError("scenario_sync_sha256_invalid")
    return raw


def _safe_name(value: object, code: str) -> str:
    result = str(value or "").strip().lower()
    if not _NAME_RE.fullmatch(result):
        raise ScenarioSyncError(code)
    return result


def _safe_version(value: object) -> str:
    result = str(value or "").strip()
    if not _VERSION_RE.fullmatch(result):
        raise ScenarioSyncError("scenario_sync_version_invalid")
    return result


def _safe_file(value: object, code: str) -> str:
    result = str(value or "").strip()
    path = Path(result)
    if not _FILE_RE.fullmatch(result) or path.is_absolute() or ".." in path.parts:
        raise ScenarioSyncError(code)
    return result


def _state_dir(config: Any) -> Path:
    path = Path(str(getattr(config, "state_db_path", "") or "")).expanduser()
    if not path.is_absolute() or not path.name:
        raise ScenarioSyncError("scenario_sync_state_path_invalid")
    return path.resolve().parent


def runtime_root(config: Any) -> Path:
    install_dir = Path(str(getattr(config, "mcd_install_dir", "/opt/mcd") or "/opt/mcd")).expanduser()
    if not install_dir.is_absolute() or install_dir.is_symlink():
        raise ScenarioSyncError("scenario_sync_runtime_path_invalid")
    return install_dir / "runtime" / RUNTIME_DIRECTORY


def _runtime_rows(payload: Mapping[str, Any], *, allow_empty: bool = False) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    raw_rows = payload.get("scenarios")
    if not isinstance(raw_rows, list) or not raw_rows and not allow_empty:
        raise ScenarioSyncError("scenario_sync_scenarios_invalid")
    seen: set[tuple[str, str]] = set()
    for raw in raw_rows:
        if not isinstance(raw, Mapping):
            raise ScenarioSyncError("scenario_sync_scenario_invalid")
        allowed = {
            "id", "version", "entrypoint", "package", "dependencies", "download_url",
            "execution_contract", "scenario_catalog", "scenario_cache",
            "patch_catalog", "patch_cache", "zip_artifact_catalog", "zip_artifact_cache",
            "upgrade_transition", "scenario_catalog_integrity",
        }
        if not set(raw).issubset(allowed) or not {"id", "version", "entrypoint", "package", "dependencies", "download_url"}.issubset(raw):
            raise ScenarioSyncError("scenario_sync_scenario_fields_invalid")
        scenario_id = _safe_name(raw.get("id"), "scenario_sync_id_invalid")
        version = _safe_version(raw.get("version"))
        key = (scenario_id, version)
        if key in seen:
            raise ScenarioSyncError("scenario_sync_duplicate_scenario")
        seen.add(key)
        entrypoint = _safe_file(raw.get("entrypoint"), "scenario_sync_entrypoint_invalid")
        package = raw.get("package")
        if not isinstance(package, Mapping) or set(package) != {"file", "sha256", "size"}:
            raise ScenarioSyncError("scenario_sync_package_invalid")
        package_file = _safe_file(package.get("file"), "scenario_sync_package_file_invalid")
        package_sha = _raw_sha(package.get("sha256"))
        size = package.get("size")
        if type(size) is not int or not 1 <= size <= MAX_PACKAGE_BYTES:
            raise ScenarioSyncError("scenario_sync_package_size_invalid")
        dependencies = raw.get("dependencies")
        if not isinstance(dependencies, list):
            raise ScenarioSyncError("scenario_sync_dependencies_invalid")
        normalized_dependencies: list[dict[str, str]] = []
        for dependency in dependencies:
            if not isinstance(dependency, Mapping) or set(dependency) != {"id", "version"}:
                raise ScenarioSyncError("scenario_sync_dependency_invalid")
            normalized_dependencies.append({
                "id": _safe_name(dependency.get("id"), "scenario_sync_dependency_id_invalid"),
                "version": _safe_version(dependency.get("version")),
            })
        url = str(raw.get("download_url") or "").strip()
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.netloc or parsed.query or parsed.fragment or parsed.username or parsed.password:
            raise ScenarioSyncError("scenario_sync_download_url_invalid")
        row = {
            "id": scenario_id,
            "version": version,
            "entrypoint": entrypoint,
            "package": {"file": package_file, "sha256": package_sha, "size": size},
            "dependencies": normalized_dependencies,
            "download_url": url,
        }
        for key in ("execution_contract", "scenario_catalog", "scenario_cache", "patch_catalog", "patch_cache", "zip_artifact_catalog", "zip_artifact_cache"):
            if key not in raw:
                continue
            value = raw[key]
            if not isinstance(value, str) or not value.strip() or "\x00" in value:
                raise ScenarioSyncError("scenario_sync_reference_invalid")
            if key == "execution_contract":
                if value != "standalone-cli-v1":
                    raise ScenarioSyncError("scenario_sync_execution_contract_invalid")
                row[key] = value
                continue
            if key.endswith("_cache") and (not Path(value).is_absolute() or Path(value).is_symlink()):
                raise ScenarioSyncError("scenario_sync_cache_reference_invalid")
            if not key.endswith("_cache") and not (value.startswith("https://") or Path(value).is_absolute()):
                raise ScenarioSyncError("scenario_sync_reference_invalid")
            row[key] = value.strip()
        if "upgrade_transition" in raw:
            transition = raw["upgrade_transition"]
            if not isinstance(transition, Mapping):
                raise ScenarioSyncError("scenario_sync_upgrade_transition_invalid")
            row["upgrade_transition"] = dict(transition)
        if "scenario_catalog_integrity" in raw:
            pin = raw["scenario_catalog_integrity"]
            if not isinstance(pin, Mapping) or set(pin) != {"sha256", "size"} or type(pin.get("size")) is not int or not 1 <= pin["size"] <= MAX_PACKAGE_BYTES:
                raise ScenarioSyncError("scenario_sync_catalog_pin_invalid")
            row["scenario_catalog_integrity"] = {"sha256": "sha256:" + _raw_sha(pin["sha256"]), "size": pin["size"]}
            if row.get("execution_contract") != "standalone-cli-v1" or not str(row.get("scenario_catalog", "")).startswith("https://"):
                raise ScenarioSyncError("scenario_sync_catalog_pin_invalid")
        if "execution_contract" in row and row["execution_contract"] != "standalone-cli-v1":
            raise ScenarioSyncError("scenario_sync_execution_contract_invalid")
        rows.append(row)
    return rows


def _manifest_projection(*, family: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "schema": RUNTIME_SCHEMA,
        "family": family,
        "runtime_directory": RUNTIME_DIRECTORY,
        "scenarios": [
            {
                "id": row["id"],
                "version": row["version"],
                "entrypoint": row["entrypoint"],
                "package": {
                    "file": row["package"]["file"],
                    "sha256": "sha256:" + _raw_sha(row["package"]["sha256"]),
                    "size": row["package"]["size"],
                },
                "dependencies": row["dependencies"],
                **{key: row[key] for key in ("execution_contract", "scenario_catalog", "scenario_cache", "patch_catalog", "patch_cache", "zip_artifact_catalog", "zip_artifact_cache", "upgrade_transition", "scenario_catalog_integrity") if key in row},
            }
            for row in rows
        ],
    }


def _verify_publisher_offer(config: Any, offer: Mapping[str, Any], enrollment: Mapping[str, str]) -> None:
    """The publisher key is installed locally outside the MCC transport."""
    path = _state_dir(config) / "scenario-publisher.pub"
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)) as file:
            metadata = os.fstat(file.fileno())
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid not in {0, os.geteuid()} or metadata.st_mode & 0o022:
                raise ValueError("untrusted key file")
            key = file.read(68).strip()
        signature = offer.get("publisher_signature")
        if not re.fullmatch(r"[a-f0-9]{64}", key) or not isinstance(signature, str) or not re.fullmatch(r"[a-f0-9]{128}", signature):
            raise ValueError("publisher signature or key is missing")
        unsigned = {name: value for name, value in offer.items() if name != "publisher_signature"}
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(key)).verify(
            bytes.fromhex(signature), b"mcd-scenario-publication-v1\x00" + _canonical(unsigned),
        )
    except (OSError, UnicodeError, ValueError, InvalidSignature) as exc:
        raise ScenarioSyncError("scenario_sync_publisher_untrusted") from exc

    for row in _runtime_rows(offer):
        if any(name.endswith("_cache") for name in row):
            raise ScenarioSyncError("scenario_sync_remote_cache_reference")
        for name in ("download_url", "scenario_catalog", "patch_catalog", "zip_artifact_catalog"):
            if name in row:
                _require_enrolled_origin(row[name], enrollment["origin"])


def _require_enrolled_origin(url: str, expected: str) -> None:
    parsed = urlsplit(url)
    if (f"{parsed.scheme}://{parsed.netloc}" != expected or parsed.username or parsed.password
            or parsed.query or parsed.fragment):
        raise ScenarioSyncError("scenario_sync_origin_mismatch")


def _validate_sync(config: Any, value: Mapping[str, Any]) -> tuple[str, str, list[dict[str, Any]]]:
    if value.get("schema") != SYNC_SCHEMA or value.get("contract_version") != CONTRACT_VERSION:
        raise ScenarioSyncError("scenario_sync_schema_invalid")
    if value.get("runtime_directory") != RUNTIME_DIRECTORY or value.get("replace") is not True:
        raise ScenarioSyncError("scenario_sync_runtime_invalid")
    family = _safe_name(value.get("family"), "scenario_sync_family_invalid")
    rows = _runtime_rows(value)
    expected_manifest = "sha256:" + _sha256(_canonical(_manifest_projection(family=family, rows=rows)))
    if str(value.get("manifest_sha256") or "").lower() != expected_manifest:
        raise ScenarioSyncError("scenario_sync_manifest_sha256_mismatch")
    for row in rows:
        parsed = urlsplit(row["download_url"])
        # The sync envelope itself arrived through the authenticated MCC
        # control transport.  Its absolute artifact URL is therefore the
        # publication authority; a legacy control-plane URL may legitimately
        # use another origin (or plain HTTP on a private transport).  Keep the
        # artifact boundary independently strict instead of pinning it to that
        # legacy origin.
        if parsed.scheme != "https" or not parsed.netloc or parsed.query or parsed.fragment or parsed.username or parsed.password:
            raise ScenarioSyncError("scenario_sync_download_url_invalid")
        expected_prefix = f"/api/v1/agent/scenarios/{family}/{row['id']}/{row['version']}/artifact"
        if parsed.path != expected_prefix:
            raise ScenarioSyncError("scenario_sync_download_path_invalid")
        if row.get("scenario_catalog_integrity"):
            _closure_location(Path("/"), row)
            catalog = urlsplit(row["scenario_catalog"])
            if not catalog.path.startswith(f"/api/v1/agent/scenarios/{family}/{row['id']}/{row['version']}/catalog/"):
                raise ScenarioSyncError("scenario_sync_catalog_url_invalid")
    return family, str(value["manifest_sha256"]).lower(), rows


def _package_path(root: Path, row: Mapping[str, Any]) -> Path:
    package = row["package"]
    return root / str(row["id"]) / str(row["version"]) / str(package["file"])


def _package_matches(path: Path, row: Mapping[str, Any]) -> bool:
    try:
        package = row["package"]
        return path.is_file() and not path.is_symlink() and path.stat().st_size == int(package["size"]) and _sha256(path.read_bytes()) == _raw_sha(package["sha256"])
    except (OSError, ValueError, TypeError, KeyError):
        return False


def read_runtime(config: Any, *, verify_objects: bool = True) -> dict[str, Any]:
    """Return the verified projection sent back to MCC, or an empty object."""
    try:
        root = runtime_root(config)
        manifest_path = root / "manifest.json"
        value = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(value, Mapping) or value.get("schema") != RUNTIME_SCHEMA or value.get("runtime_directory") != RUNTIME_DIRECTORY:
            return {}
        family = _safe_name(value.get("family"), "scenario_sync_family_invalid")
        rows = _runtime_rows({
            "schema": SYNC_SCHEMA,
            "contract_version": CONTRACT_VERSION,
            "family": family,
            "runtime_directory": RUNTIME_DIRECTORY,
            "replace": True,
            "manifest_sha256": value.get("manifest_sha256"),
            "scenarios": [dict(row, download_url="https://invalid.invalid") for row in value.get("scenarios", [])],
        }, allow_empty=True)
        manifest = _manifest_projection(family=family, rows=rows)
        expected = "sha256:" + _sha256(_canonical(manifest))
        if str(value.get("manifest_sha256") or "").lower() != expected:
            return {}
        for row in rows if verify_objects else []:
            if not _package_matches(_package_path(root, row), row):
                return {}
            if row.get("scenario_catalog_integrity") and not _closure_matches(root, row):
                return {}
        result = {**manifest, "manifest_sha256": expected,
                  "update_policy": {"default": "auto", "held": _update_holds(config)}}
        policy = value.get("update_policy")
        if policy == result["update_policy"] and value.get("publication_manifest_sha256"):
            result["publication_manifest_sha256"] = "sha256:" + _raw_sha(value["publication_manifest_sha256"])
        return result
    except (OSError, ValueError, TypeError, KeyError, JSONDecodeError, ScenarioSyncError):
        return {}


def local_scenario(config: Any, scenario_id: str) -> dict[str, Any] | None:
    runtime = read_runtime(config, verify_objects=False)
    for row in runtime.get("scenarios", []):
        if row.get("id") != scenario_id:
            continue
        root = runtime_root(config)
        path = _package_path(root, row)
        if (not _package_matches(path, row)
                or row.get("scenario_catalog_integrity") and not _closure_matches(root, row)):
            return None
        package = row["package"]
        media_type = "application/x-sh" if str(package["file"]).lower().endswith((".sh", ".bash")) else "application/x-elf"
        digest = "sha256:" + _raw_sha(package["sha256"])
        revision = str(row["version"])
        return {
            "id": str(row["id"]),
            "version": revision,
            "entrypoint": str(row["entrypoint"]),
            "path": str(path),
            "pin": {
                "artifact_path": str(path),
                "artifact_grant": "mcc-state-sync",
                "artifact_digest": digest,
                "artifact_size_bytes": int(package["size"]),
                "artifact_media_type": media_type,
                "artifact_revision": revision,
                "artifact_trust_mode": "mcc_catalog_sha256",
                "artifact_transport": "mcc_authenticated_api",
                "trusted_catalog": {
                    "source": "mcc",
                    "transport": "mcc_authenticated_api",
                    "status": "active",
                    "revision": revision,
                    "artifact_digest": digest,
                },
                **{key: row[key] for key in ("execution_contract", "scenario_catalog", "scenario_cache", "patch_catalog", "patch_cache", "zip_artifact_catalog", "zip_artifact_cache", "upgrade_transition", "scenario_catalog_integrity") if key in row},
            },
        }
    return None


def migration_provider_operations(config: Any) -> set[str]:
    selected = local_scenario(config, MIGRATION_SCENARIO)
    if selected is None:
        return set()
    directory = Path(selected["path"]).parent / "bundle"
    contract = directory / "contract-v3.json"
    try:
        standalone = directory / "standalone-manifest.json"
        files = _closure_files(standalone)
        pin = next((item for item in files if item["path"] == contract.name), None)
        if pin is None or not _package_matches(contract, {"package": pin}):
            return set()
        value = json.loads(contract.read_bytes())
        operations = value.get("registered_migration_operations", [])
        if (value.get("scenario_id") != MIGRATION_SCENARIO or value.get("scenario_revision") != selected["version"]
                or not isinstance(operations, list) or not all(isinstance(item, str) for item in operations)):
            return set()
        return set(operations)
    except (OSError, ValueError, TypeError, KeyError):
        return set()


def _download(config: Any, row: Mapping[str, Any], destination: Path, *, registration=None) -> None:
    url = str(row["download_url"])
    from mcd_agent.mcc_instance_operations import local_enrollment, open_enrolled_request
    enrolled = local_enrollment(config) if registration is None else None
    headers = {"Accept": "application/octet-stream"}
    if registration is not None:
        _require_enrolled_origin(url, registration["mcc_origin"])
        headers["Authorization"] = f"Bearer {registration['catalog_credential']}"
    elif enrolled:
        _require_enrolled_origin(url, enrolled["origin"])
        headers.update({
            "X-MCD-Enrollment-Token": enrolled["token"],
            "X-MCD-Enrolled-Host": enrolled["host_name"],
            "X-MCD-Agent-ID": enrolled["agent_id"],
            "X-MCD-Host-Fingerprint": enrolled["host_fingerprint"],
        })
    else:
        headers["Authorization"] = f"Bearer {getattr(config, 'mcc_token', '')}"
    req = mcc_request(url, headers=headers)
    opener = open_enrolled_request if enrolled or registration is not None else request.urlopen
    try:
        with opener(req, timeout=60) as response:
            content = response.read(MAX_PACKAGE_BYTES + 1)
    except (HTTPError, URLError, OSError, TimeoutError) as exc:
        raise ScenarioSyncError("scenario_sync_download_failed") from exc
    package = row["package"]
    if len(content) != int(package["size"]) or _sha256(content) != package["sha256"]:
        raise ScenarioSyncError("scenario_sync_package_integrity_mismatch")
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = destination.with_name("." + destination.name + ".tmp")
    try:
        with temporary.open("xb") as handle:
            os.chmod(temporary, 0o600)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def _write_receipt(config: Any, receipt: Mapping[str, Any]) -> None:
    directory = _state_dir(config) / "scenario-sync"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / "last-receipt.json"
    temporary = path.with_name("." + path.name + ".tmp")
    with temporary.open("x", encoding="utf-8") as handle:
        os.chmod(temporary, 0o600)
        handle.write(_canonical(dict(receipt)).decode("utf-8") + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def _closure_location(root: Path, row: Mapping[str, Any]) -> tuple[Path, str, str]:
    from mcd_agent.scenario_rules import _safe_relative
    url = urlsplit(str(row.get("scenario_catalog") or ""))
    prefix = f"/api/v1/agent/scenarios/"
    # Only the existing catalog route for this exact published release.
    tail = f"/{row['id']}/{row['version']}/catalog/"
    if (url.scheme != "https" or not url.netloc or url.username or url.password or url.query or url.fragment
        or not url.path.startswith(prefix) or tail not in url.path):
        raise ScenarioSyncError("scenario_sync_catalog_url_invalid")
    base, relative = url.path.split(tail, 1)
    family = base[len(prefix):]
    if not _NAME_RE.fullmatch(family):
        raise ScenarioSyncError("scenario_sync_catalog_url_invalid")
    relative = _safe_relative(relative, "scenario_sync_catalog_path_invalid")
    origin = f"https://{url.netloc}{base}{tail}"
    return root / row["id"] / row["version"] / "bundle", relative, origin


def published_api_origin(config: Any, *, scenario_id: str, revision: str, catalog_sha256: str) -> str:
    """Use the HTTPS authority of an exact, currently selected MCC closure."""
    runtime = read_runtime(config, verify_objects=False)
    for row in runtime.get("scenarios", []):
        integrity = row.get("scenario_catalog_integrity") or {}
        if (row["id"] == scenario_id and row["version"] == revision
                and integrity.get("sha256") == "sha256:" + catalog_sha256):
            _, _, catalog_base = _closure_location(runtime_root(config), row)
            url = urlsplit(catalog_base)
            if url.path.startswith(f"/api/v1/agent/scenarios/{runtime['family']}/{scenario_id}/{revision}/catalog/"):
                return f"https://{url.netloc}"
    return ""


def _closure_files(manifest_path: Path) -> list[Mapping[str, Any]]:
    from mcd_agent.scenario_rules import _safe_relative
    doc = json.loads(manifest_path.read_bytes())
    if not isinstance(doc, Mapping) or doc.get("schema") != "mcc-standalone-scenario-manifest-v1" or not isinstance(doc.get("publication"), Mapping) or doc["publication"].get("status") not in {"published", "active", "verified", "ready"}:
        raise ScenarioSyncError("scenario_sync_catalog_manifest_invalid")
    files = doc.get("files")
    if not isinstance(files, list) or not 1 <= len(files) <= 256:
        raise ScenarioSyncError("scenario_sync_catalog_manifest_invalid")
    seen = set()
    total = 0
    for item in files:
        if not isinstance(item, Mapping):
            raise ScenarioSyncError("scenario_sync_catalog_manifest_invalid")
        relative = _safe_relative(item.get("path"), "scenario_sync_catalog_path_invalid")
        if relative in seen or type(item.get("size")) is not int or not 0 <= item["size"] <= MAX_PACKAGE_BYTES:
            raise ScenarioSyncError("scenario_sync_catalog_manifest_invalid")
        _raw_sha(item.get("sha256"))
        seen.add(relative)
        total += item["size"]
    if total > 64 * 1024 * 1024:
        raise ScenarioSyncError("scenario_sync_catalog_manifest_invalid")
    return files


def _closure_matches(root: Path, row: Mapping[str, Any]) -> bool:
    try:
        directory, relative, _url = _closure_location(root, row)
        if not _package_matches(directory / relative, {"package": row["scenario_catalog_integrity"]}):
            return False
        return all(_package_matches(directory / item["path"], {"package": item}) for item in _closure_files(directory / relative))
    except (OSError, ValueError, TypeError, KeyError):
        return False


def _sync_closure(config: Any, row: Mapping[str, Any], stage: Path, *, registration=None) -> None:
    from mcd_agent.scenario_rules import load_local_command_rules
    directory, relative, base_url = _closure_location(stage, row)
    available = [_package_path(stage, row)]
    download = partial(_download, registration=registration) if registration is not None else _download

    def obtain(relative: str, pin: Mapping[str, Any]) -> None:
        target = directory / relative
        normalized = {"package": {**pin, "sha256": _raw_sha(pin["sha256"])}, "download_url": base_url + quote(relative, safe="/")}
        if not _package_matches(target, normalized):
            cached = next((path for path in available if path != target and _package_matches(path, normalized)), None)
            if cached is None:
                cached = _matching_cached_bytes(stage, normalized)
            if cached is not None:
                target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                shutil.copyfile(cached, target)
                target.chmod(0o600)
            else:
                download(config, normalized, target)
    obtain(relative, row["scenario_catalog_integrity"])
    files = _closure_files(directory / relative)
    available.extend(directory / item["path"] for item in files)
    for item in files:
        if item["path"] == relative:
            raise ScenarioSyncError("scenario_sync_catalog_self_reference")
        obtain(item["path"], item)
    if registration is not None and row["id"] == MIGRATION_SCENARIO:
        standalone = json.loads((directory / relative).read_bytes())
        entrypoint = standalone.get("entrypoint") or {}
        same = (standalone.get("scenario_id") == row["id"] and entrypoint.get("executable") is True
                and row["entrypoint"] == row["package"]["file"]
                and type(entrypoint.get("size")) is int and entrypoint["size"] == row["package"]["size"]
                and _raw_sha(entrypoint["sha256"]) == _raw_sha(row["package"]["sha256"])
                and any(item["path"] == entrypoint.get("path") and item["size"] == entrypoint["size"]
                        and _raw_sha(item["sha256"]) == _raw_sha(entrypoint["sha256"]) for item in files))
        if not same:
            raise ScenarioSyncError("scenario_sync_executable_binding_invalid")
        return
    records = load_local_command_rules(config, catalog_root=stage, active_rows=[row])
    if not any(Path(record["catalog_path"]) == directory / relative for record in records):
        raise ScenarioSyncError("scenario_sync_catalog_rules_invalid")


def _cached_package(root: Path, row: Mapping[str, Any]) -> Path | None:
    from mcd_agent.scenario_rules import _safe_relative
    current = _package_path(root, row)
    if _package_matches(current, row):
        return current
    if row.get("scenario_catalog_integrity"):
        try:
            directory, relative, _url = _closure_location(root, row)
            manifest_path = directory / relative
            if _package_matches(manifest_path, {"package": row["scenario_catalog_integrity"]}):
                manifest = json.loads(manifest_path.read_bytes())
                candidate = directory / _safe_relative(manifest["entrypoint"]["path"], "scenario_sync_catalog_path_invalid")
                if _package_matches(candidate, row):
                    return candidate
        except (OSError, ValueError, KeyError, TypeError):
            pass
    return _matching_cached_bytes(root, row)


def _matching_cached_bytes(root: Path, row: Mapping[str, Any]) -> Path | None:
    # Cache location or delivery provenance is not an execution authority.
    # Only the selected task's expected size/digest matters here.
    try:
        return next((path for path in root.rglob("*") if _package_matches(path, row)), None)
    except OSError:
        return None


def _update_holds(config: Any) -> list[str]:
    values = getattr(config, "scenario_update_holds", [])
    if not isinstance(values, list) or len(values) > 512 or any(
        not isinstance(item, str) or not _NAME_RE.fullmatch(item) for item in values
    ):
        raise ScenarioSyncError("scenario_update_holds_invalid")
    return sorted(set(values))


def _validate_registered_offer(family: str, rows: list[dict], registration: dict) -> None:
    origin = registration.get("mcc_origin", "")
    if family != "debian" or not registration.get("catalog_credential"):
        raise ScenarioSyncError("scenario_sync_registration_unavailable")
    if len({row["id"] for row in rows}) != len(rows):
        raise ScenarioSyncError("scenario_sync_duplicate_scenario")
    for row in rows:
        if (row["id"] not in _REGISTERED_SCENARIOS or not row.get("scenario_catalog_integrity")
                or any(name.endswith("_cache") for name in row)):
            raise ScenarioSyncError("scenario_sync_registered_selection_invalid")
        for name in ("download_url", "scenario_catalog", "patch_catalog", "zip_artifact_catalog"):
            if name in row:
                _require_enrolled_origin(row[name], origin)


def accept_registered_reply(config: Any, registration: dict, reply: dict) -> dict | None:
    """Apply one authenticated offer from the accepted ordinary state response."""
    from mcd_agent.api import registration_for_state
    from mcd_agent.source_operation import source_operation_lease

    offer = reply.get("scenario_sync") if isinstance(reply, dict) else None
    if not isinstance(offer, dict) or reply.get("sequence") != registration["sequence"] or reply.get("duplicate"):
        return None
    lock_path = _state_dir(config) / "scenario-sync.lock"
    with source_operation_lease(config), os.fdopen(os.open(
            lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600), "wb") as lock:
        metadata = os.fstat(lock.fileno())
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid() or metadata.st_mode & 0o077:
            raise ScenarioSyncError("scenario_sync_lock_invalid")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        current = registration_for_state(config.state_db_path)
        if not current or any(current.get(key) != registration.get(key)
                              for key in ("host_uid", "agent_id", "generation", "mcc_origin", "catalog_credential")):
            return None
        return apply_sync(config, offer, registration=current)


def apply_sync(config: Any, value: Mapping[str, Any], *, registration=None) -> dict[str, Any]:
    """Validate, fetch and atomically activate one MCC runtime catalog."""
    from mcd_agent.mcc_instance_operations import local_enrollment
    try:
        enrolled = local_enrollment(config) if registration is None else None
        if enrolled:
            _verify_publisher_offer(config, value, enrolled)
        family, manifest_sha, rows = _validate_sync(config, value)
        if registration is not None:
            _validate_registered_offer(family, rows, registration)
        download = partial(_download, registration=registration) if registration is not None else _download
        holds = _update_holds(config)
        current = read_runtime(config)
        policy = {"default": "auto", "held": holds}
        if (current.get("publication_manifest_sha256") == manifest_sha or
            current.get("manifest_sha256") == manifest_sha and not holds):
            receipt = {"schema": "mcd-scenario-sync-receipt-v1", "status": "already_current", "manifest_sha256": manifest_sha, "family": family}
            _write_receipt(config, receipt)
            return receipt
        previous = current.get("scenarios", [])
        incoming_ids = {row["id"] for row in rows}
        # A publication is an update offer, never a cache deletion list.
        # Held and unpublished local selections keep their verified bytes.
        previous_by_id = {row["id"]: row for row in previous}
        kept_ids = {row["id"] for row in previous if row["id"] in holds or row["id"] not in incoming_ids}
        for row in rows:
            old = previous_by_id.get(row["id"])
            if old and row["id"] not in holds and old["version"] == row["version"] and (
                _manifest_projection(family=family, rows=[old]) != _manifest_projection(family=family, rows=[row])
            ):
                raise ScenarioSyncError("scenario_sync_revision_conflict")
            if old and tuple(map(int, old["version"].split("."))) >= tuple(map(int, row["version"].split("."))):
                kept_ids.add(row["id"])
        retained = [row for row in previous if row["id"] in kept_ids]
        incoming = [row for row in rows if row["id"] not in holds and row["id"] not in kept_ids]
        effective = retained + incoming
        effective_manifest = _manifest_projection(family=family, rows=effective)
        effective_sha = "sha256:" + _sha256(_canonical(effective_manifest))
        root = runtime_root(config)
        parent = root.parent
        parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        stage = Path(tempfile.mkdtemp(prefix=".scenario-sync-", dir=str(parent)))
        if root.exists() and root.is_dir() and not root.is_symlink():
            # State sync is an additive transport.  Preserve unrelated
            # preinstalled/manual bundles while replacing only the rows in
            # this verified MCC payload.
            shutil.copytree(root, stage, dirs_exist_ok=True, symlinks=False)
        cached: list[str] = []
        downloaded: list[str] = []
        try:
            current_root = root
            for row in incoming:
                destination = _package_path(stage, row)
                current_path = _cached_package(current_root, row)
                if current_path is not None:
                    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    shutil.copyfile(current_path, destination)
                    cached.append(f"{row['id']}@{row['version']}")
                else:
                    download(config, row, destination)
                    downloaded.append(f"{row['id']}@{row['version']}")
                if row.get("scenario_catalog_integrity"):
                    _sync_closure(config, row, stage, registration=registration)
            manifest = {**effective_manifest, "manifest_sha256": effective_sha,
                        "publication_manifest_sha256": manifest_sha, "update_policy": policy}
            manifest_path = stage / "manifest.json"
            manifest_path.write_bytes(_canonical(manifest) + b"\n")
            os.chmod(manifest_path, 0o600)
            old = parent / (".scenario-old-" + secrets.token_hex(8))
            if root.exists() or root.is_symlink():
                os.replace(root, old)
            try:
                os.replace(stage, root)
            except OSError:
                if old.exists():
                    os.replace(old, root)
                raise
            if old.exists():
                shutil.rmtree(old)
            receipt = {"schema": "mcd-scenario-sync-receipt-v1", "status": "activated", "manifest_sha256": manifest_sha,
                       "effective_manifest_sha256": effective_sha, "update_policy": policy,
                       "family": family, "cached": cached, "downloaded": downloaded}
            _write_receipt(config, receipt)
            return receipt
        finally:
            if stage.exists():
                shutil.rmtree(stage, ignore_errors=True)
    except ScenarioSyncError as exc:
        receipt = {"schema": "mcd-scenario-sync-receipt-v1", "status": "failed", "reason": exc.code}
        try:
            _write_receipt(config, receipt)
        except Exception:
            pass
        return receipt
    except (OSError, ValueError, TypeError, KeyError) as exc:
        receipt = {"schema": "mcd-scenario-sync-receipt-v1", "status": "failed", "reason": "scenario_sync_activation_failed"}
        try:
            _write_receipt(config, receipt)
        except Exception:
            pass
        return receipt
