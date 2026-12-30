"""Registered-catalog ingress for the existing Mautic plugin transaction."""

from __future__ import annotations

import argparse
from contextlib import closing
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from typing import Any
from urllib import error, parse, request

from mcd_agent import api_mautic_queue, plugin_jobs
from mcd_agent.config import load_config
from mcd_agent.enrollment import _NoRedirect
from mcd_agent.instance_uid import canonical_instance_uid
from mcd_agent.maintenance_mode import instance_maintenance_paused
from mcd_agent.mautic_local_context import load_cached_install
from mcd_agent.mcc_transport import mcc_request
from mcd_scheduler_core.model import COMMAND_SEPARATOR
from mcd_mautic_queue_provider.state import HybridTaskStore


MUTATIONS = {
    "plugin-install": "install",
    "plugin-update": "update",
    "plugin-reinstall": "reinstall",
    "plugin-remove": "remove",
}
OPERATIONS = set(MUTATIONS) | {"plugin-status"}
_CATALOG = "/api/v1/agent/catalog/plugins"
_DIGEST = re.compile(r"[0-9a-f]{64}")
_UID = re.compile(r"[a-z0-9][a-z0-9_.:-]{2,127}")
_PACKAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,254}")
_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}")
_MAX_MANIFEST = 16 * 1024 * 1024


def _validate(
    operation: str, inputs: dict[str, Any], artifact_pins: Any,
) -> tuple[str, list[tuple[dict[str, Any], dict[str, Any] | None]]]:
    if operation not in MUTATIONS:
        raise ValueError("plugin_request_invalid")
    digest = inputs.get("manifest_sha256")
    if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
        raise ValueError("plugin_publication_identity_invalid")
    if "selections" in inputs:
        selections = inputs["selections"]
        if set(inputs) != {"manifest_sha256", "selections"} or not isinstance(selections, list) or not selections:
            raise ValueError("plugin_request_invalid")
    else:
        selections = [{key: value for key, value in inputs.items() if key != "manifest_sha256"}]

    fields = {"plugin_uid", "package_uid"}
    if operation != "plugin-remove":
        fields |= {"plugin_package", "target_version"}
    plugin_uids = set()
    package_uids = set()
    for selection in selections:
        if not isinstance(selection, dict) or set(selection) != fields:
            raise ValueError("plugin_request_invalid")
        for field in ("plugin_uid", "package_uid"):
            if not isinstance(selection[field], str) or not _UID.fullmatch(selection[field]):
                raise ValueError("plugin_publication_identity_invalid")
        if operation != "plugin-remove" and (
            not isinstance(selection["plugin_package"], str) or not _PACKAGE.fullmatch(selection["plugin_package"])
            or not isinstance(selection["target_version"], str) or not _VERSION.fullmatch(selection["target_version"])
        ):
            raise ValueError("plugin_publication_identity_invalid")
        plugin_uids.add(selection["plugin_uid"])
        package_uids.add(selection["package_uid"])
    if len(plugin_uids) != len(selections) or len(package_uids) != len(selections):
        raise ValueError("plugin_selection_duplicate")

    pins = {}
    if operation == "plugin-remove":
        if artifact_pins not in (None, []):
            raise ValueError("plugin_request_invalid")
    else:
        if not isinstance(artifact_pins, list) or len(artifact_pins) != len(selections):
            raise ValueError("plugin_artifact_pin_required")
        for pin in artifact_pins:
            if (not isinstance(pin, dict) or set(pin) != {"id", "sha256", "size"}
                    or not isinstance(pin["id"], str) or pin["id"] not in package_uids or pin["id"] in pins
                    or not isinstance(pin["sha256"], str) or not _DIGEST.fullmatch(pin["sha256"])
                    or type(pin["size"]) is not int or not 1 <= pin["size"] <= 2**31 - 1):
                raise ValueError("plugin_artifact_pin_invalid")
            pins[pin["id"]] = pin
    return digest, [(selection, pins.get(selection["package_uid"])) for selection in selections]


def _bound_install(cfg, instance_uid: str, root: str | None = None):
    install = load_cached_install(cfg, instance_uid=instance_uid, root=root)
    path = Path(install.root)
    if (str(install.runtime or "host") != "host" or not path.is_dir()
            or not path.is_absolute() or path == Path("/") or path.resolve() != path
            or (root is not None and install.root != root)):
        raise ValueError("plugin_instance_binding_changed")
    return install


def capabilities(cfg, registration: dict | None) -> list[str]:
    from mcd_agent.plugins import _cluster_plugin_required

    if not registration:
        return []
    operations = {"plugin-status"}
    scopes = registration.get("capabilities", [])
    if registration.get("catalog_credential") and not _cluster_plugin_required(cfg):
        operations.update(MUTATIONS)
    return sorted(operations.intersection(scopes))


def local_status(cfg, instance_uid: str, inputs: dict[str, Any]) -> dict[str, Any]:
    from mcd_agent.state_push import _plugin_inventory_observation

    install = _bound_install(cfg, instance_uid)
    value = inputs.get("plugin_uid")
    if "plugin_uid" in inputs and (not isinstance(value, str) or not _UID.fullmatch(value)):
        raise ValueError("plugin_publication_identity_invalid")
    result = _plugin_inventory_observation(install, None)
    if result.get("status") != "ok":
        raise ValueError("plugin_inventory_unavailable")
    if value is not None:
        # Discovery binds physical bundles. Do not equate guessed projection
        # IDs with the installed version or report an unobserved one absent.
        result = {**result, "requested_plugin_uid": value, "selection_status": "catalog_binding_required"}
    return result


def enqueue(cfg, receipt: dict[str, Any], inputs: dict[str, Any], pins: Any, registration: dict | None) -> None:
    from mcd_agent.plugins import _cluster_plugin_required

    operation = receipt["operation"]
    _validate(operation, inputs, pins)
    if _cluster_plugin_required(cfg):
        raise ValueError("plugin_task_backend_unsupported")
    if (not registration or receipt["host_uid"] != registration["host_uid"]
            or receipt["generation"] not in (0, registration["generation"])
            or operation not in registration.get("capabilities", [])
            or not registration.get("catalog_credential")):
        raise ValueError("plugin_catalog_registration_unavailable")
    install = _bound_install(cfg, receipt["instance_uid"])
    if instance_maintenance_paused(cfg, install.root):
        raise ValueError("instance_maintenance_admission_blocked")
    payload = {"operation": operation, "input": inputs, "pins": pins}
    encoded = json.dumps(payload, separators=(",", ":"))
    config = Path(str(cfg.config_file_path or ""))
    if not config.is_file():
        raise ValueError("plugin_task_runtime_unavailable")
    command = [
        sys.executable, "-I", "-m", "mcd_agent.api_plugin_queue", "--config", str(config.resolve()),
        "--root", install.root, "--instance-uid", install.instance_uid, "--operation-id", receipt["operation_id"],
        "--generation", str(registration["generation"]),
    ]
    # Linux limits each argv entry separately from the whole command. JSON
    # escapes non-ASCII characters, so each chunk has at most this many bytes.
    chunk_size = 32 * 1024
    for offset in range(0, len(encoded), chunk_size):
        command.append("--request=" + encoded[offset:offset + chunk_size])
    if any(COMMAND_SEPARATOR in arg or "\x00" in arg for arg in command):
        raise ValueError("plugin_task_runtime_unavailable")
    with closing(HybridTaskStore(cfg.state_db_path, cfg, migrate=False)) as store:
        store.enqueue_bound_request(
            root=install.root, task_type="plugins_apply", entity_id=None, command_str=COMMAND_SEPARATOR.join(command),
            timeout_sec=max(6 * 60 * 60, cfg.command_timeout_sec), request_key=api_mautic_queue.request_key(receipt),
            subject_id=install.instance_uid,
        )


def _check_compatibility(cfg, install, row):
    from mcd_agent.mautic_root_mapping import discover_root_mapping
    from mcd_agent.mautic_version_cache import read_mautic_version_evidence_read_only

    lines = row.get("mautic_versions", [])
    if not isinstance(lines, list) or any(
        not isinstance(line, str) or not re.fullmatch(r"[1-9][0-9]*\.[0-9]+", line) for line in lines
    ):
        raise ValueError("plugin_mautic_constraints_invalid")
    if lines:
        version = read_mautic_version_evidence_read_only(install.root)
        line = ".".join(str(version.get("version") or "").split(".")[:2])
        if version.get("source") != "static_metadata" or line not in lines:
            raise ValueError("plugin_mautic_version_incompatible")
    constraint = row.get("php_constraint")
    if constraint in (None, ""):
        return
    if not isinstance(constraint, str) or len(constraint) > 400 or "\x00" in constraint:
        raise ValueError("plugin_php_constraint_invalid")
    php = Path(install.runtime_php_bin or cfg.php_bin)
    if not php.is_absolute():
        raise ValueError("plugin_php_compatibility_unavailable")
    try:
        user = pwd.getpwnam(install.runtime_user or cfg.mautic_run_as_user)
    except KeyError as exc:
        raise ValueError("plugin_php_compatibility_unavailable") from exc
    if user.pw_uid == 0:
        raise ValueError("plugin_php_compatibility_unavailable")
    project = Path(discover_root_mapping(install.root)["project_root"])
    autoload = next(
        (path for path in (project / "vendor/autoload.php", Path(install.root) / "vendor/autoload.php")
         if path.is_file() and path.resolve().is_relative_to(project)),
        None,
    )
    if autoload is None:
        raise ValueError("plugin_php_compatibility_unavailable")
    script = (
        'require $argv[1]; '
        'if (!class_exists("Composer\\Semver\\Semver")) { exit(3); } '
        'exit(\\Composer\\Semver\\Semver::satisfies(PHP_VERSION, $argv[2]) ? 0 : 1);'
    )
    try:
        command = [str(php), "-r", script, "--", str(autoload), constraint]
        if os.geteuid() != user.pw_uid:
            command = ["sudo", "-n", "-u", user.pw_name, "--", *command]
        result = subprocess.run(
            command,
            timeout=10, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("plugin_php_compatibility_unavailable") from exc
    if result.returncode:
        raise ValueError("plugin_php_version_incompatible" if result.returncode == 1
                         else "plugin_php_compatibility_unavailable")


def _canonical_manifest(data: bytes, *, major: int, digest: str) -> dict:
    if len(data) > _MAX_MANIFEST:
        raise ValueError("plugin_catalog_response_too_large")
    try:
        manifest = json.loads(data)
        if (not isinstance(manifest, dict) or type(manifest.get("manifest_version")) is not int
                or manifest["manifest_version"] != 1 or type(manifest.get("mautic_major")) is not int
                or manifest["mautic_major"] != major or not isinstance(manifest.get("plugins"), list)):
            raise ValueError
        canonical = json.dumps(manifest, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (ValueError, RecursionError) as exc:
        raise ValueError("plugin_catalog_response_invalid") from exc
    if hashlib.sha256(canonical.encode()).hexdigest() != digest:
        raise ValueError("plugin_catalog_manifest_mismatch")
    return manifest


def _cache_directory(cfg, directory: Path) -> Path:
    cache_root = getattr(cfg, "custom_cache_dir", None)
    if not cache_root:
        return directory
    cache = Path(cache_root) / "mautic-plugin-publications"
    if not cache.is_absolute() or cache.resolve() != cache:
        raise ValueError("plugin_catalog_cache_invalid")
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    return cache


def _read_publication(registration, cfg, install, manifest_digest, selections, directory):
    from mcd_agent.plugins import PreparedPluginPublication

    origin = registration["mcc_origin"]
    parsed = parse.urlsplit(origin)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.path or parsed.username or parsed.password
            or parsed.query or parsed.fragment):
        raise ValueError("plugin_catalog_origin_invalid")
    headers = {"Authorization": f"Bearer {registration['catalog_credential']}", "Accept": "application/json"}
    major = install.mautic_major
    cache = _cache_directory(cfg, directory)
    manifest_path = cache / f"{manifest_digest}.json"
    opener = request.build_opener(_NoRedirect())
    try:
        if manifest_path.is_symlink() or not manifest_path.is_file():
            raise FileNotFoundError
        with manifest_path.open("rb") as stream:
            manifest = _canonical_manifest(stream.read(_MAX_MANIFEST + 1), major=major, digest=manifest_digest)
    except (OSError, ValueError):
        body = {"schema": "mcd-plugin-catalog-request-v1", "host_uid": registration["host_uid"],
                "agent_id": registration["agent_id"], "generation": registration["generation"],
                "mautic_major": major, "manifest_sha256": manifest_digest}
        with opener.open(mcc_request(
            origin + _CATALOG, data=json.dumps(body).encode(), method="POST",
            headers={**headers, "Content-Type": "application/json"},
        ), timeout=20) as response:
            data = response.read(_MAX_MANIFEST + 1)
        manifest = _canonical_manifest(data, major=major, digest=manifest_digest)
        with tempfile.TemporaryDirectory(dir=cache) as staging:
            tmp = Path(staging) / "manifest.json"
            tmp.write_bytes(data)
            tmp.replace(manifest_path)
    packages = {}
    for selection, pin in selections:
        package_uid = selection["package_uid"]
        matches = [row for row in manifest["plugins"] if isinstance(row, dict)
                   and row.get("package_uid") == package_uid]
        if (len(matches) != 1 or matches[0].get("plugin_uid") != selection["plugin_uid"]
                or matches[0].get("enabled") is not True):
            raise ValueError("plugin_catalog_package_mismatch")
        if pin is None:
            packages[package_uid] = None
            continue
        row = matches[0]
        if (row.get("version") != selection["target_version"] or row.get("package") != selection["plugin_package"]
                or row.get("sha256") != pin["sha256"] or type(row.get("size_bytes")) is not int
                or row["size_bytes"] != pin["size"]):
            raise ValueError("plugin_catalog_package_mismatch")
        _check_compatibility(cfg, install, row)
        url = f"{origin}{_CATALOG}/artifacts/{pin['sha256']}/{parse.quote(package_uid, safe='')}"
        path = _prepare_archive(cache, selection["plugin_package"], pin, url, headers["Authorization"], opener)
        packages[package_uid] = (path, url)
    return PreparedPluginPublication(manifest, origin + _CATALOG, packages)


def _prepare_archive(cache: Path, package: str, pin: dict, url: str, authorization: str, opener) -> Path:
    # The filesystem component uses the suffix to choose ZIP or tar.
    # tarfile detects tar compression from the bytes, including .tar.gz.
    legacy_path = cache / f"{pin['sha256']}.zip"
    archive_path = legacy_path if package.lower().endswith(".zip") else cache / f"{pin['sha256']}.tar"
    if _archive_matches(archive_path, pin):
        return archive_path
    with tempfile.TemporaryDirectory(dir=cache) as staging:
        path = Path(staging) / package
        if archive_path != legacy_path and _archive_matches(legacy_path, pin):
            shutil.copyfile(legacy_path, path)
            if _archive_matches(path, pin):
                path.replace(archive_path)
                return archive_path
            path.unlink()
        remaining, digest = pin["size"], hashlib.sha256()
        with (opener.open(mcc_request(url, headers={"Authorization": authorization}),
                          timeout=90) as response, path.open("xb") as file):
            while remaining:
                chunk = response.read(min(remaining, 1024 * 1024))
                if not chunk:
                    raise ValueError("plugin_artifact_size_mismatch")
                file.write(chunk)
                digest.update(chunk)
                remaining -= len(chunk)
            if response.read(1):
                raise ValueError("plugin_artifact_size_mismatch")
        if digest.hexdigest() != pin["sha256"]:
            raise ValueError("plugin_artifact_digest_mismatch")
        path.replace(archive_path)
    return archive_path


def _archive_matches(path: Path, pin: dict) -> bool:
    try:
        if path.is_symlink() or not path.is_file():
            return False
        with path.open("rb") as stream:
            if os.fstat(stream.fileno()).st_size != pin["size"]:
                return False
            digest = hashlib.sha256()
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
            return digest.hexdigest() == pin["sha256"]
    except OSError:
        return False


def main(argv: list[str] | None = None) -> int:
    from mcd_agent.api import registration_for_state
    from mcd_agent.plugins import plugin_filesystem_component_preflight, run_plugins_machine

    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("config", "root", "instance-uid", "operation-id"):
        parser.add_argument(f"--{field}", required=True)
    parser.add_argument("--request", action="append", required=True)
    parser.add_argument("--generation", type=int, required=True)
    args = parser.parse_args(argv)
    stage = "preflight"
    try:
        cfg = load_config(args.config, allow_recover_from_mcc=False)
        registration = registration_for_state(cfg.state_db_path, include_capabilities=True)
        if (not registration or registration["generation"] != args.generation
                or not registration.get("catalog_credential")):
            raise ValueError("plugin_catalog_registration_unavailable")
        install = _bound_install(cfg, args.instance_uid, args.root)
        if instance_maintenance_paused(cfg, install.root):
            raise ValueError("instance_maintenance_admission_blocked")
        payload = json.loads("".join(args.request))
        operation, inputs, pins = payload["operation"], payload["input"], payload["pins"]
        manifest_digest, selections = _validate(operation, inputs, pins)
        if operation not in registration["capabilities"]:
            raise ValueError("plugin_operation_scope_revoked")
        if type(install.mautic_major) is not int or install.mautic_major < 1:
            raise ValueError("plugin_mautic_major_unavailable")
        # Prepare the provider inside the durable job. API admission stays local
        # and a verified installed provider needs no catalog round-trip.
        component = plugin_filesystem_component_preflight(cfg, refresh=False)
        if component["status"] != "ready":
            component = plugin_filesystem_component_preflight(cfg, registered_catalog=registration)
            if component["status"] != "ready":
                raise ValueError(component.get("reason") or "plugin_filesystem_component_unavailable")
        with tempfile.TemporaryDirectory(prefix="mcd-registered-plugin-") as directory:
            publication = _read_publication(registration, cfg, install, manifest_digest, selections, Path(directory))
            active = registration_for_state(cfg.state_db_path, include_capabilities=True)
            if (not active or active["registration_id"] != registration["registration_id"]
                    or active["generation"] != args.generation or operation not in active["capabilities"]):
                raise ValueError("plugin_operation_scope_revoked")
            if instance_maintenance_paused(cfg, install.root):
                raise ValueError("instance_maintenance_admission_blocked")
            stage = "execution"
            # Native post-steps use the public patch catalogue on the
            # registration origin. Private downloads above never use this config.
            cfg = replace(cfg, mcc_url=registration["mcc_origin"], mcc_token=None, plugins_repo_fallback_ip=None)
            return run_plugins_machine(
                config=cfg, instance_uid=canonical_instance_uid(install.instance_uid), expected_root=install.root,
                plugin_uids=[selection["plugin_uid"] for selection, _ in selections],
                package_uids=[selection["package_uid"] for selection, _ in selections],
                action=MUTATIONS[operation],
                operation_id=args.operation_id, publication=publication,
            )
    except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
        code = str(exc) if isinstance(exc, ValueError) and re.fullmatch(r"[a-z0-9_]{1,80}", str(exc)) else (
            "plugin_catalog_transport_failed" if isinstance(exc, error.URLError) else "plugin_task_failed"
        )
        print(f"MCD_REGISTERED_PLUGIN_ERROR={stage}:{code}", flush=True)
        return 2


def terminal_result(state_db_path: Path, receipt: dict[str, Any]) -> tuple[dict | None, str]:
    output_path, _ = plugin_jobs.output_paths(str(state_db_path), receipt["operation_id"])
    stdout = plugin_jobs.read_tail(output_path, limit=256 * 1024)
    native = plugin_jobs.terminal_from_output(stdout)
    if native is not None:
        unsigned = {key: value for key, value in native.items() if key != "receipt_sha256"}
        if (native.get("operation_id") == receipt["operation_id"]
                and native.get("instance_uid") == canonical_instance_uid(receipt["instance_uid"])
                and native.get("action") == MUTATIONS[receipt["operation"]]
                and plugin_jobs.with_receipt(unsigned)["receipt_sha256"] == native.get("receipt_sha256")):
            return native, "plugin_operation_failed"
        return None, "plugin_terminal_receipt_binding_invalid"
    for line in reversed(stdout.splitlines()):
        marker = re.fullmatch(r"MCD_REGISTERED_PLUGIN_ERROR=(preflight|execution):([a-z0-9_]{1,80})", line)
        if marker:
            return None, marker[2]
    return None, "plugin_terminal_receipt_missing"


if __name__ == "__main__":
    raise SystemExit(main())
