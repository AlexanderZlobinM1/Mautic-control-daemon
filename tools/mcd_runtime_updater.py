#!/usr/bin/python3 -I
"""Poll the registered MCC catalog and activate an exactly pinned runtime."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
from typing import Any
from urllib import error, request
from urllib.parse import urlsplit


_PREFIX = "/api/v1/agent/catalog/runtime"
_DIGEST = re.compile(r"[a-f0-9]{64}")
_VERSION = re.compile(r"1\.(?:8|9|[1-9][0-9]+)\.(?:0|[1-9][0-9]*)")
_SAFE_PACKAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,159}\.tar\.gz")


class CatalogError(ValueError):
    pass


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _read_registration(db_path: Path) -> dict[str, Any] | None:
    auth_db = db_path.resolve().parent / "mcd-api-auth.db"
    if not auth_db.is_file():
        return None
    conn = sqlite3.connect(auth_db.as_uri() + "?mode=ro", uri=True, timeout=5.0)
    try:
        conn.row_factory = sqlite3.Row
        fields = {row[1] for row in conn.execute("PRAGMA table_info(api_registration)")}
        if "catalog_credential" not in fields:
            return None
        row = conn.execute(
            "SELECT host_uid,agent_id,generation,mcc_origin,catalog_credential "
            "FROM api_registration WHERE singleton=1",
        ).fetchone()
        return dict(row) if row is not None and row["catalog_credential"] else None
    finally:
        conn.close()


def _origin(value: str) -> str:
    parsed = urlsplit(value)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or parsed.password is not None
            or parsed.path or parsed.query or parsed.fragment or value != f"https://{parsed.netloc}"):
        raise CatalogError("runtime_catalog_origin_invalid")
    return value


def _catalog_artifact(response: Any, *, origin: str, binding: dict[str, Any], current: str, transport: str = "https") -> dict[str, Any] | None:
    if (not isinstance(response, dict) or response.get("schema") != "mcc-mcd-runtime-catalog-v1"
            or any(response.get(key) != value for key, value in binding.items())
            or type(response.get("generation")) is not int or response.get("current_version") != current):
        raise CatalogError("runtime_catalog_binding_invalid")
    if transport == "apt" and response.get("transport") != "apt":
        raise CatalogError("runtime_catalog_transport_mismatch")
    status = response.get("status")
    target = response.get("target_version")
    artifact = response.get("artifact")
    if status == "up_to_date" and target == current and artifact is None:
        return None
    if (status != "update_available" or response.get("policy") not in {"dev", "test", "approved", "lts"}
            or not isinstance(target, str) or not _VERSION.fullmatch(target)
            or tuple(map(int, target.split("."))) <= tuple(map(int, current.split(".")))):
        raise CatalogError("runtime_catalog_target_invalid")
    if transport == "apt":
        if artifact is not None:
            raise CatalogError("runtime_catalog_transport_mismatch")
        return {"target": target}
    if not isinstance(artifact, dict):
        raise CatalogError("runtime_catalog_artifact_invalid")
    archive_digest = artifact.get("sha256")
    manifest_digest = artifact.get("manifest_sha256")
    size = artifact.get("size_bytes")
    url = artifact.get("package_url")
    if (not isinstance(archive_digest, str) or not _DIGEST.fullmatch(archive_digest)
            or not isinstance(manifest_digest, str) or not _DIGEST.fullmatch(manifest_digest)
            or type(size) is not int or size < 1 or not isinstance(url, str)):
        raise CatalogError("runtime_catalog_artifact_invalid")
    prefix = f"{origin}{_PREFIX}/artifacts/{archive_digest}/"
    if not url.startswith(prefix) or not _SAFE_PACKAGE.fullmatch(url.removeprefix(prefix)):
        raise CatalogError("runtime_catalog_artifact_url_invalid")
    return {"target": target, "url": url, "sha256": archive_digest, "manifest_sha256": manifest_digest, "size": size}


def _download(opener, artifact: dict[str, Any], headers: dict[str, str], cache: Path) -> Path:
    cache.mkdir(parents=True, mode=0o700, exist_ok=True)
    expected_size = artifact["size"]
    expected_sha = artifact["sha256"]
    path = cache / f"{expected_sha}.tar.gz"
    if path.is_file() and not path.is_symlink() and path.stat().st_size == expected_size:
        cached_digest = hashlib.sha256()
        with path.open("rb") as handle:
            while block := handle.read(1024 * 1024):
                cached_digest.update(block)
        if cached_digest.hexdigest() == expected_sha:
            return path
    if shutil.disk_usage(cache).free <= expected_size:
        raise CatalogError("runtime_catalog_disk_space_insufficient")
    req = request.Request(artifact["url"], headers=headers)
    with tempfile.NamedTemporaryFile(dir=cache, prefix=".runtime-", delete=False) as handle:
        temporary = Path(handle.name)
        try:
            digest = hashlib.sha256()
            remaining = expected_size
            with opener.open(req, timeout=30) as response:
                while remaining:
                    block = response.read(min(remaining, 1024 * 1024))
                    if not block:
                        break
                    handle.write(block)
                    digest.update(block)
                    remaining -= len(block)
                if remaining or response.read(1) or digest.hexdigest() != expected_sha:
                    raise CatalogError("runtime_catalog_archive_mismatch")
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    return path


def _load_tool(filename: str):
    path = Path(__file__).resolve().with_name(filename)
    spec = importlib.util.spec_from_file_location(path.stem, path)
    if spec is None or spec.loader is None:
        raise CatalogError("runtime_bootstrap_unavailable")
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    return tool


def _load_bridge():
    return _load_tool("mcd_runtime_bootstrap.py")


def _catalog_request(opener, registration, current: str, transport: str, headers: dict[str, str]) -> dict | None:
    origin = _origin(registration["mcc_origin"])
    binding = {key: registration[key] for key in ("host_uid", "agent_id", "generation")}
    payload = {"schema": "mcd-runtime-catalog-request-v1", **binding, "current_version": current}
    if transport == "apt":
        payload["transport"] = transport
    req = request.Request(origin + _PREFIX, json.dumps(payload).encode(),
                          headers={**headers, "Content-Type": "application/json"}, method="POST")
    with opener.open(req, timeout=12) as response:
        raw = response.read(32769)
        if len(raw) > 32768:
            raise CatalogError("runtime_catalog_response_too_large")
        return _catalog_artifact(json.loads(raw), origin=origin, binding=binding,
                                 current=current, transport=transport)


def run(install_dir: Path, bridge, opener, *, generation: int | None = None) -> dict[str, Any]:
    owner_path = install_dir / "etc" / "runtime-update-owner"
    transport = owner_path.read_text(encoding="utf-8").strip() if owner_path.is_file() else "https"
    if transport not in {"https", "apt"}:
        raise CatalogError("runtime_update_owner_invalid")
    config = install_dir / "etc" / "mcd.toml"
    apt = _load_tool("mcd_runtime_apt.py") if transport == "apt" else None
    if apt is not None:
        try:
            recovered = apt.recover(install_dir, bridge, config)
        except bridge.BackupInProgress:
            return {"status": "deferred", "reason": "backup_in_progress"}
        except bridge.ActivationBusy:
            return {"status": "deferred", "reason": "activation_lease_busy"}
        except apt.AptBusy:
            return {"status": "deferred", "reason": "apt_busy"}
        except apt.AptUpdateError as exc:
            raise CatalogError(str(exc)) from exc
        if recovered is not None:
            return recovered
    runtime = bridge._runtime_config_snapshot(config).get("runtime", {})
    if not isinstance(runtime, dict):
        raise CatalogError("runtime_catalog_update_config_invalid")
    if (runtime.get("mcd_update_policy") == "off"
            or (generation is None and runtime.get("mcd_auto_update_enabled", True) is not True)):
        return {"status": "disabled"}
    current = json.loads((install_dir / "runtime" / bridge.MANIFEST_NAME).read_text())["version"]
    if not isinstance(current, str) or not _VERSION.fullmatch(current):
        return {"status": "disabled", "reason": "runtime_catalog_stable_agent_required"}
    state_path = Path(runtime.get("state_db_path") or (install_dir / "var" / "mcd-state.db"))
    registration = _read_registration(state_path)
    if registration is None:
        return {"status": "disabled", "reason": "runtime_catalog_registration_required"}
    if generation is not None and registration["generation"] != generation:
        raise CatalogError("runtime_catalog_registration_changed")
    headers = {
        "Authorization": f"Bearer {registration['catalog_credential']}",
        "User-Agent": f"mcd-agent/{current} corporate-managed/1.0",
    }
    artifact = _catalog_request(opener, registration, current, transport, headers)
    if artifact is None:
        return {"status": "up_to_date", "version": current}
    if apt is not None:
        def admitted():
            return (_read_registration(state_path) == registration
                    and owner_path.read_text(encoding="utf-8").strip() == "apt"
                    and bridge._runtime_config_snapshot(config).get("runtime", {}) == runtime
                    and _catalog_request(opener, registration, current, transport, headers) == artifact)

        try:
            return {"previous_version": current, **apt.apply(install_dir, bridge, config, current, artifact["target"], admitted)}
        except bridge.BackupInProgress:
            return {"status": "deferred", "reason": "backup_in_progress", "version": current}
        except bridge.ActivationBusy:
            return {"status": "deferred", "reason": "activation_lease_busy", "version": current}
        except apt.AptBusy:
            return {"status": "deferred", "reason": "apt_busy"}
        except apt.AptUpdateError as exc:
            raise CatalogError(str(exc)) from exc
    archive = _download(opener, artifact, headers, install_dir / "var" / "updates" / "catalog")
    if _read_registration(state_path) != registration:
        raise CatalogError("runtime_catalog_registration_changed")
    if owner_path.is_file() and owner_path.read_text(encoding="utf-8").strip() != "https":
        raise CatalogError("runtime_update_owner_changed")
    args = bridge._parser().parse_args([
        "--install-dir", str(install_dir), "--config", str(config), "--archive", str(archive),
        "--expected-target", artifact["target"], "--expected-archive-sha256", artifact["sha256"],
        "--expected-manifest-sha256", artifact["manifest_sha256"], "--custom-cache-dir", str(install_dir / "var" / "custom"),
        "--durable-recovery", "--companion-service", "mcd-api",
    ])
    try:
        result = bridge.bridge(args)
    except bridge.BackupInProgress:
        return {"status": "deferred", "reason": "backup_in_progress", "version": current}
    except bridge.ActivationBusy:
        return {"status": "deferred", "reason": "activation_lease_busy", "version": current}
    return {"status": "updated", "version": result["target"], "receipt": result["receipt"]}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--install-dir", type=Path, default=Path("/opt/mcd"))
    parser.add_argument("--operation-id")
    parser.add_argument("--registration-generation", type=int)
    parser.add_argument("--adopt-apt", action="store_true", help="Adopt an already active, byte-identical standalone runtime during recovery")
    parser.add_argument("--recover-pending", action="store_true", help="Recover a local activation without contacting MCC")
    options = parser.parse_args(argv)
    if options.adopt_apt and (os.geteuid() != 0 or options.recover_pending or options.operation_id
                              or options.registration_generation is not None):
        parser.error("APT recovery adoption requires a separate local root invocation")
    if options.operation_id and (options.registration_generation is None or options.registration_generation < 1
                                 or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", options.operation_id)):
        parser.error("invalid registered update operation")
    bridge = _load_bridge()
    install_dir = options.install_dir.resolve()
    if options.recover_pending:
        return bridge.main(["--install-dir", str(install_dir), "--recover-pending"])
    try:
        if options.adopt_apt:
            apt = _load_tool("mcd_runtime_apt.py")
            try:
                result = apt.adopt(install_dir, bridge, install_dir / "etc/mcd.toml")
            except bridge.BackupInProgress:
                result = {"status": "deferred", "reason": "backup_in_progress"}
            except bridge.ActivationBusy:
                result = {"status": "deferred", "reason": "activation_lease_busy"}
            except apt.AptBusy:
                result = {"status": "deferred", "reason": "apt_busy"}
            except apt.AptUpdateError as exc:
                raise CatalogError(str(exc)) from exc
        else:
            result = run(install_dir, bridge, request.build_opener(_NoRedirect()),
                         generation=options.registration_generation)
    except CatalogError as exc:
        result = {"status": "failed", "reason": str(exc)}
    except error.HTTPError as exc:
        result = {"status": "failed", "reason": f"runtime_catalog_http_{exc.code}"}
        exc.close()
    except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
        result = {"status": "failed", "reason": type(exc).__name__}
    if options.operation_id:
        result["operation_id"] = options.operation_id
    print(json.dumps(result, sort_keys=True))
    return 1 if result["status"] in {"failed", "rolled_back"} else 0


if __name__ == "__main__":
    raise SystemExit(main())
