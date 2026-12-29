#!/usr/bin/env python3
"""Install a pinned runtime-only package without a production checkout.

The normal 1.5.127 updater expects ``pyproject.toml`` in the downloaded
archive.  A runtime-only release intentionally does not contain that checkout
file, so the legacy updater cannot perform the first transition by itself.
This small, separately transported component installer performs that one
transition without editing MCC, changing update policy, or touching Mautic
configuration/data.

The bridge is deliberately fail-closed:

* it accepts a locally transported archive and verifies its detached manifest;
* it takes the same durable MCD update lease and scheduler admission barrier;
* an unreadable/active backup lock aborts before mutation;
* the wheel is installed and imported from the managed venv before restart;
* verified artifacts are activated under ``/opt/mcd/runtime``;
* a forbidden production checkout is only a post-verification cleanup target;
* the supervisor uses ``WorkingDirectory=/opt/mcd`` and ``KillMode=process``;
* failure restores only the old runtime artifact, managed-venv package and
  running service.

It is not part of the runtime archive. The active supervisor imports the
installed wheel from managed-venv site-packages.

An already runtime-only DEV host may also receive an explicitly authorized
same-version rebuild.  That path is disabled by default and requires exact
target, archive and manifest pins; the incoming manifest must differ from the
active manifest.  It exists for immutable unlisted DEV candidates and never
turns a mutable version label into an implicit update channel.
"""

from __future__ import annotations

import argparse
import ast
import base64
from contextlib import ExitStack, contextmanager, nullcontext
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import zipfile
from datetime import datetime, timezone
from typing import Any, Iterator

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10 on Ubuntu 22.04.
    import tomli as tomllib  # type: ignore[no-redef]

try:
    import fcntl
except ImportError:  # pragma: no cover - the bridge is POSIX-only
    fcntl = None  # type: ignore[assignment]


MANIFEST_NAME = "mcd-runtime-manifest.json"
MANIFEST_SCHEMA = "mcd-runtime-package-v1"
SCHEDULER_CORE_LAYOUT = "scheduler-core-v1"
REQUIRED_RUNTIME_FILES = {
    "mcd_agent/__init__.py",
    "mcd_agent/daemon.py",
    "mcd_agent/state_push.py",
    "mcd_agent/mcd_control.py",
}
RECEIPT_SCHEMA = "mcd-runtime-bootstrap-receipt-v1"
RECEIPT_NAME = "runtime-bootstrap-receipt.json"
COMPONENT_MODULES = {
    "mcd-scheduler-core": "mcd_scheduler_core",
    "mcd-mautic-queue-provider": "mcd_mautic_queue_provider",
    "mcd-backup-provider": "mcd_backup_provider",
}
CORE_PROVIDER_MODULES = {
    "mcd-runtime-provider": "mcd_agent",
    "mcd-mautic-queue-provider": "mcd_mautic_queue_provider",
    "mcd-backup-provider": "mcd_backup_provider",
}
MANAGED_COMPONENT_MODULES = set(COMPONENT_MODULES.values()) | set(CORE_PROVIDER_MODULES.values())
MANAGED_DISTRIBUTION_PREFIXES = {
    name.replace("-", "_") for name in set(COMPONENT_MODULES) | set(CORE_PROVIDER_MODULES) | {"mcd-agent"}
}
MANAGED_CONSOLE_SCRIPTS = (
    "mcd-agent", "mcd-cli", "mcd-api", "mcd-scenario-runner", "mcd-commercial-key", "mcd-commercial-endpoint-cutover",
)
STATE_NAME = "mcd-self-update.json"
SERVICE_DROPIN_NAME = "99-mcd-runtime-package.conf"
DURABLE_PAUSE_MARKER = b"mcd-runtime-bootstrap-durable\n"
FORBIDDEN_TOP_LEVEL = {
    ".git",
    ".pytest_cache",
    "ALGORITHM.md",
    "CHANGELOG.md",
    "README.md",
    "TECHNICAL_DEBT.md",
    "TEST_ALGORITHM.md",
    "docs",
    "tests",
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "tox.ini",
}
MUTABLE_RUNTIME_CACHE_DIRECTORIES = {"scenario"}


class BridgeError(RuntimeError):
    """A fail-closed bridge validation or mutation error."""


class BackupInProgress(BridgeError):
    """A backup provider still owns an activation-blocking lease."""


class ActivationBusy(BridgeError):
    """A local process owns the source or scheduler admission lease."""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _version_key(value: str) -> tuple[int, int, int]:
    numbers = [part for part in re.sub(r"[^0-9.]", ".", value).split(".") if part.isdigit()]
    while len(numbers) < 3:
        numbers.append("0")
    return tuple(int(part) for part in numbers[:3])  # type: ignore[return-value]


def _safe_relative(root: Path, raw_name: str) -> Path:
    name = str(raw_name or "").strip()
    if not name or Path(name).is_absolute():
        raise BridgeError(f"unsafe archive/manifest path: {raw_name!r}")
    candidate = (root / name).resolve()
    try:
        candidate.relative_to(root.resolve())
    except ValueError as exc:
        raise BridgeError(f"archive/manifest path escapes root: {raw_name!r}") from exc
    return candidate


# The transported installer is self-contained: keep these pure data checks
# equivalent to the installed universal_workload consumer, with no source imports.
def _universal_relative_path(value: Any) -> str:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise RuntimeError("universal resource path is invalid")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or path.as_posix() != value:
        raise RuntimeError("universal resource path is invalid")
    return value


def _universal_selected_resource(ref: dict[str, Any]) -> dict[str, Any]:
    """Adapt the existing host runtime-map reference to the shared data cache."""
    fields = {"schema", "key", "file", "sha256", "size_bytes", "resource_root", "catalog", "files"}
    if (not isinstance(ref, dict) or set(ref) != fields
            or ref["schema"] != "mcc-universal-workload-resource-ref-v1"
            or type(ref["size_bytes"]) is not int or ref["size_bytes"] < 0):
        raise RuntimeError("selected universal workload resource reference is invalid")
    _universal_relative_path(ref["file"])
    selected = {key: ref[key] for key in ("key", "file", "sha256", "size_bytes")}
    selected.update(kind="data_only_no_entrypoint", entrypoint=None,
                    resource={key: ref[key] for key in ("resource_root", "catalog", "files")})
    _universal_selection_pins(selected)
    return selected


def _universal_selection_pins(selected: dict[str, Any]) -> tuple[str, dict[str, Any], dict[str, Any]]:
    if (selected.get("kind") != "data_only_no_entrypoint"
            or selected.get("entrypoint") is not None
            or selected.get("key") in {".", ".."}
            or not re.fullmatch(r"[A-Za-z0-9_.-]+", str(selected.get("key", "")))):
        raise RuntimeError("selected universal resource must be data-only with an exact key")
    descriptor = selected.get("resource")
    if not isinstance(descriptor, dict):
        raise RuntimeError("selected universal resource descriptor is missing")
    root = _universal_relative_path(descriptor.get("resource_root"))
    rows = descriptor.get("files")
    if not isinstance(rows, list) or not rows:
        raise RuntimeError("selected universal resource member pins are missing")
    pins: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise RuntimeError("selected universal resource member pin is invalid")
        name = _universal_relative_path(row.get("path"))
        if (not name.startswith(root + "/") or name in pins
                or not re.fullmatch(r"[0-9a-f]{64}", str(row.get("sha256", "")))
                or type(row.get("size_bytes")) is not int or row["size_bytes"] < 0):
            raise RuntimeError("selected universal resource member pin is invalid")
        pins[name] = row
    catalog_pin = descriptor.get("catalog")
    if not isinstance(catalog_pin, dict) or pins.get(catalog_pin.get("path")) != catalog_pin:
        raise RuntimeError("selected universal resource catalog pin is missing or inconsistent")
    return root, pins, catalog_pin


def _universal_verify_archive(raw: bytes, selected: dict[str, Any]) -> dict[str, Any]:
    """Verify immutable data before a package install or cache preseed mutates state."""
    root, pins, catalog_pin = _universal_selection_pins(selected)
    if "size_bytes" in selected and len(raw) != selected["size_bytes"]:
        raise RuntimeError("selected universal resource archive size mismatch")
    # Recheck the bytes opened for parsing, rather than trusting a mutable path.
    if hashlib.sha256(raw).hexdigest() != selected["sha256"]:
        raise RuntimeError("selected universal resource archive checksum mismatch")
    members: dict[str, Any] = {}
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as archive:
        for member in archive:
            if member.isdir():
                continue
            name = _universal_relative_path(member.name)
            pin = pins.get(name)
            if not member.isfile() or name in members or pin is None or member.size != pin["size_bytes"]:
                raise RuntimeError("selected universal resource has an unexpected member")
            stream = archive.extractfile(member)
            if stream is None:
                raise RuntimeError("selected universal resource member is unreadable")
            data = stream.read()
            if hashlib.sha256(data).hexdigest() != pin["sha256"]:
                raise RuntimeError("selected universal resource member checksum mismatch")
            members[name] = json.loads(data)
    if set(members) != set(pins):
        raise RuntimeError("selected universal resource required member is missing")
    catalog = members[catalog_pin["path"]]
    if not isinstance(catalog, dict):
        raise RuntimeError("selected universal resource catalog is invalid")
    return {"root": root, "catalog": catalog, "members": members, "pins": pins}



def _runtime_dependency_wheelhouse(stage: Path, manifest: dict[str, Any]) -> Path | None:
    """Admit an optional complete flat wheelhouse through the existing payload pins."""
    declared = manifest.get("dependency_wheelhouse")
    root = stage / "wheelhouse"
    payload = manifest.get("payload_sha256", {})
    if declared is None:
        if root.exists() or root.is_symlink() or any(str(name).startswith("wheelhouse/") for name in payload):
            raise RuntimeError("runtime dependency wheelhouse is undeclared")
        return None
    if declared != "wheelhouse" or root.is_symlink() or not root.is_dir() or not isinstance(payload, dict):
        raise RuntimeError("runtime dependency wheelhouse is invalid")
    entries = sorted(root.iterdir())
    if not entries:
        raise RuntimeError("runtime dependency wheelhouse is empty")
    names = set()
    for path in entries:
        if (path.is_symlink() or not path.is_file() or path.suffix != ".whl"
                or re.fullmatch(r"[A-Za-z0-9_.+-]+\.whl", path.name) is None):
            raise RuntimeError("runtime dependency wheelhouse contains a non-wheel")
        name = "wheelhouse/" + path.name
        expected = payload.get(name)
        if not isinstance(expected, str) or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise RuntimeError("runtime dependency wheelhouse checksum mismatch")
        names.add(name)
    listed = {name for name in payload if str(name).startswith("wheelhouse/")}
    if listed != names:
        raise RuntimeError("runtime dependency wheelhouse closure mismatch")
    return root


def _validate_manifest(stage: Path) -> dict[str, Any]:
    manifest_path = stage / MANIFEST_NAME
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise BridgeError(f"runtime manifest unreadable: {manifest_path}: {exc}") from exc
    if not isinstance(raw, dict) or str(raw.get("schema") or "") != MANIFEST_SCHEMA:
        raise BridgeError(f"unsupported runtime manifest schema: {manifest_path}")
    version = str(raw.get("version") or "").strip()
    wheel_name = str(raw.get("wheel") or "").strip()
    requirements_name = str(raw.get("requirements") or "").strip()
    payload = raw.get("payload_sha256")
    if not version or not wheel_name or not requirements_name or not isinstance(payload, dict):
        raise BridgeError("runtime manifest is incomplete")

    listed: set[str] = set()
    for raw_name, expected in payload.items():
        name = str(raw_name or "").strip()
        expected_sha = str(expected or "").strip().lower()
        file_path = _safe_relative(stage, name)
        if not file_path.is_file() or not re.fullmatch(r"[0-9a-f]{64}", expected_sha):
            raise BridgeError(f"runtime manifest payload is invalid: {name}")
        actual = _sha256(file_path).lower()
        if actual != expected_sha:
            raise BridgeError(f"runtime manifest payload checksum mismatch: {name}")
        listed.add(name)

    for name in MUTABLE_RUNTIME_CACHE_DIRECTORIES:
        cache = stage / name
        if cache.exists() or cache.is_symlink():
            raise BridgeError(f"runtime package contains mutable cache directory: {name}")

    actual_files = {
        path.relative_to(stage).as_posix()
        for path in stage.rglob("*")
        if path.is_file()
        and path.name != MANIFEST_NAME
        and "__pycache__" not in path.parts
        and path.suffix != ".pyc"
    }
    unlisted = sorted(actual_files - listed)
    if unlisted:
        raise BridgeError(f"runtime manifest has unlisted payload files: {unlisted[:8]}")
    missing_required = sorted(REQUIRED_RUNTIME_FILES - listed)
    if missing_required:
        raise BridgeError(f"runtime manifest is missing required import files: {missing_required}")
    for forbidden in FORBIDDEN_TOP_LEVEL:
        if (stage / forbidden).exists():
            raise BridgeError(f"runtime-only payload contains forbidden material: {forbidden}")

    _runtime_dependency_wheelhouse(stage, raw)
    wheel_path = _safe_relative(stage, wheel_name)
    requirements_path = _safe_relative(stage, requirements_name)
    if not wheel_path.is_file() or not requirements_path.is_file():
        raise BridgeError("runtime manifest points to missing wheel or requirements")
    _runtime_component_wheels(stage, raw)
    if not (stage / "mcd_agent" / "__init__.py").is_file():
        raise BridgeError("runtime-only payload is missing mcd_agent package")
    ref = raw.get("universal_workload_resource_ref")
    if ref is not None:
        selected = _universal_selected_resource(ref)
        if payload.get(ref["file"]) != ref["sha256"]:
            raise BridgeError("runtime manifest does not bind the selected universal resource payload")
        _universal_verify_archive(_safe_relative(stage, ref["file"]).read_bytes(), selected)
    return raw


def _extract_archive(archive: Path, destination: Path) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="mcd-runtime-bridge-") as temp:
        extracted = Path(temp) / "payload"
        extracted.mkdir()
        try:
            with tarfile.open(archive, "r:*") as handle:
                base = extracted.resolve()
                for member in handle.getmembers():
                    target = (extracted / member.name).resolve()
                    if target != base and base not in target.parents:
                        raise BridgeError(f"archive path escapes staging root: {member.name}")
                    if member.issym() or member.islnk() or member.isdev():
                        raise BridgeError(f"runtime archive contains unsupported link/device: {member.name}")
                handle.extractall(extracted)
        except (tarfile.TarError, OSError) as exc:
            raise BridgeError(f"runtime archive extraction failed: {exc}") from exc

        entries = [entry for entry in extracted.iterdir() if entry.name != ".DS_Store"]
        root = entries[0] if len(entries) == 1 and entries[0].is_dir() else extracted
        if not any(root.iterdir()):
            raise BridgeError("runtime archive is empty")
        if destination.exists():
            shutil.rmtree(destination)
        shutil.copytree(root, destination, symlinks=False)
    return _validate_manifest(destination)


def _isolated_env() -> dict[str, str]:
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    return env


def _run(
    command: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout_sec: int = 0,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "env": env or _isolated_env(),
    }
    if cwd is not None:
        kwargs["cwd"] = str(cwd)
    if timeout_sec > 0:
        kwargs["timeout"] = timeout_sec
    try:
        proc = subprocess.run(command, **kwargs)
    except OSError as exc:
        raise BridgeError(f"command unavailable: {' '.join(command)}: {exc}") from exc
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()
        raise BridgeError(f"command failed ({proc.returncode}): {' '.join(command)}: {detail[-4000:]}")
    return proc


def _venv_python(install_dir: Path) -> Path:
    path = install_dir / "venv" / "bin" / "python"
    if not path.is_file():
        raise BridgeError(f"managed venv python not found: {path}")
    return path


def _site_dir(python: Path) -> Path:
    probe = _run(
        [
            str(python),
            "-c",
            "import site, sysconfig; print(site.getsitepackages()[0] if site.getsitepackages() else sysconfig.get_paths()['purelib'])",
        ]
    )
    path = Path((probe.stdout or "").strip())
    if not path.is_dir():
        raise BridgeError(f"managed venv site-packages not found: {path}")
    return path


def _remove_agent_shadow_hooks(site_dir: Path, forbidden_root: Path) -> list[str]:
    roots = {str(forbidden_root.resolve()), str((forbidden_root / "mcd_agent").resolve())}
    removed: list[str] = []
    for candidate in sorted(site_dir.iterdir()):
        lower = candidate.name.lower()
        remove = lower in {"mcd_agent.egg-link", "mcd-agent.egg-link"}
        remove = remove or (lower.startswith("__editable__") and "mcd_agent" in lower)
        if candidate.suffix == ".pth" and candidate.is_file():
            try:
                content = candidate.read_text(encoding="utf-8")
            except OSError:
                content = ""
            if any(root in content for root in roots):
                kept = [line for line in content.splitlines(keepends=True) if line.strip() not in roots]
                if kept:
                    candidate.write_text("".join(kept), encoding="utf-8")
                    removed.append(candidate.name)
                    continue
                remove = True
        if not remove:
            continue
        if candidate.is_dir() and not candidate.is_symlink():
            shutil.rmtree(candidate)
        else:
            candidate.unlink(missing_ok=True)
        removed.append(candidate.name)
    return removed


def _remove_agent_distribution_metadata(site_dir: Path, *, preserve_records: bool = False,
                                        keep: str = "") -> list[str]:
    """Keep pip's ownership RECORD until uninstall; clear stale metadata after."""
    removed: list[str] = []
    for candidate in sorted(site_dir.glob("mcd_agent-*.dist-info")):
        if not candidate.is_dir() or candidate.name == keep:
            continue
        if preserve_records and (candidate / "RECORD").is_file():
            continue
        shutil.rmtree(candidate)
        removed.append(candidate.name)
    return removed


def _wheel_distribution_metadata_name(wheel_path: Path) -> str:
    with zipfile.ZipFile(wheel_path) as wheel:
        names = {name.split("/", 1)[0] for name in wheel.namelist()
                 if name.startswith("mcd_agent-") and name.endswith(".dist-info/RECORD")}
    if len(names) != 1:
        raise RuntimeError("runtime wheel must contain exactly one MCD ownership RECORD")
    return names.pop()


def _runtime_component_wheels(stage: Path, manifest: dict[str, Any]) -> list[tuple[str, str, str, Path]]:
    """Validate the full managed component set before opening the install."""
    root = stage / "components"
    rows = manifest.get("component_wheels")
    layout = manifest.get("runtime_layout")
    if layout not in (None, SCHEDULER_CORE_LAYOUT):
        raise BridgeError("unknown runtime package layout")
    core_layout = layout == SCHEDULER_CORE_LAYOUT
    if re.fullmatch(r"1\.8\.\d+", str(manifest.get("version") or "")) and not core_layout:
        raise BridgeError("MCD 1.8 requires a scheduler-core runtime package")
    if core_layout and not isinstance(manifest.get("payload_sha256", {}).get("mcd_scheduler_core/runtime.py"), str):
        raise BridgeError("scheduler-core source identity is missing from the payload")
    modules = CORE_PROVIDER_MODULES if core_layout else COMPONENT_MODULES
    if rows is None:
        if core_layout or root.exists() or root.is_symlink():
            raise BridgeError("runtime component wheel directory is undeclared")
        return []
    if not isinstance(rows, dict) or set(rows) != set(modules) or root.is_symlink() or not root.is_dir():
        raise BridgeError("runtime component wheel set is incomplete")
    pins = manifest.get("payload_sha256", {})
    result = []
    for distribution in sorted(rows):
        module = modules[distribution]
        wheel_distribution = distribution.replace("-", "_")
        item = rows[distribution]
        if not isinstance(item, dict) or set(item) != {"version", "wheel"}:
            raise BridgeError("runtime component wheel descriptor is invalid")
        version, wheel = item["version"], item["wheel"]
        if not isinstance(version, str) or not re.fullmatch(r"[a-z0-9][a-z0-9.+]{0,63}", version):
            raise BridgeError("runtime component version is invalid")
        expected = f"components/{wheel_distribution}-{version}-py3-none-any.whl"
        if wheel != expected or not isinstance(pins.get(expected), str):
            raise BridgeError("runtime component wheel pin is missing")
        path = _safe_relative(stage, expected)
        if path.is_symlink() or not path.is_file() or _sha256(path) != pins[expected]:
            raise BridgeError("runtime component wheel checksum mismatch")
        metadata = f"{wheel_distribution}-{version}.dist-info/"
        with zipfile.ZipFile(path) as package:
            names = package.namelist()
            if distribution == "mcd-runtime-provider":
                entry_points = metadata + "entry_points.txt"
                if entry_points not in names or (
                    b"[mcd.task_providers.v1]\nmautic = mcd_agent.scheduler_provider:create_ticks\n"
                    not in package.read(entry_points)
                ):
                    raise BridgeError("runtime provider is missing its scheduler entry point")
        if (len(names) != len(set(names)) or f"{module}/__init__.py" not in names
                or metadata + "RECORD" not in names
                or any(not (name.startswith((module + "/", metadata))
                            or (distribution == "mcd-runtime-provider" and name == "sitecustomize.py"))
                       or ".." in PurePosixPath(name).parts or "\\" in name for name in names)):
            raise BridgeError("runtime component wheel owns unexpected paths")
        result.append((distribution, module, version, path))
    if {path.name for _, _, _, path in result} != {path.name for path in root.iterdir()}:
        raise BridgeError("runtime component wheel directory closure mismatch")
    primary = _safe_relative(stage, str(manifest["wheel"]))
    with zipfile.ZipFile(primary) as carrier:
        if core_layout:
            metadata = _wheel_distribution_metadata_name(primary) + "/"
            names = carrier.namelist()
            if (len(names) != len(set(names)) or "mcd_scheduler_core/__main__.py" not in names
                    or any(not name.startswith(("mcd_scheduler_core/", metadata))
                           or ".." in PurePosixPath(name).parts or "\\" in name for name in names)):
                raise BridgeError("main MCD wheel violates the scheduler-core package boundary")
        elif any(name.split("/", 1)[0] in modules.values() for name in carrier.namelist()):
            raise BridgeError("runtime carrier duplicates component modules")
    return result


def _is_agent_runtime_entry(path: Path) -> bool:
    """Return whether a managed-venv entry belongs to the MCD package."""
    name = path.name.lower()
    if name in MANAGED_COMPONENT_MODULES:
        return True
    if name == "sitecustomize.py" and path.is_file():
        return b"def _repair_mcd_source_shadow(" in path.read_bytes()
    if name.endswith((".dist-info", ".egg-info")) and any(
        name.startswith(module + "-") for module in MANAGED_DISTRIBUTION_PREFIXES
    ):
        return True
    if name in {"mcd_agent.egg-link", "mcd-agent.egg-link"}:
        return True
    if name.startswith("__editable__") and "mcd_agent" in name:
        return True
    if (name.startswith("mcd_agent-") or name.startswith("mcd-agent-")) and name.endswith(
        (".dist-info", ".egg-info")
    ):
        return True
    if path.suffix == ".pth" and path.is_file():
        try:
            content = path.read_text(encoding="utf-8")
        except OSError:
            return False
        return "mcd_agent" in content or "mcd-agent" in content
    return False


def _copy_runtime_entry(source: Path, destination: Path) -> None:
    if source.is_symlink():
        destination.symlink_to(os.readlink(source))
    elif source.is_dir():
        shutil.copytree(source, destination, symlinks=True)
    else:
        shutil.copy2(source, destination)


def _remove_runtime_entry(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def _snapshot_installed_runtime_package(install_dir: Path) -> Path:
    """Snapshot installed MCD venv entries before installing the successor."""
    site_dir = _site_dir(_venv_python(install_dir))
    snapshot = install_dir / "var" / "updates" / f"installed-runtime-{os.getpid()}-{time.time_ns()}"
    snapshot.mkdir(parents=True, exist_ok=False)
    (snapshot / "site-dir").write_text(str(site_dir.resolve()) + "\n", encoding="utf-8")
    for entry in sorted(site_dir.iterdir(), key=lambda item: item.name):
        if _is_agent_runtime_entry(entry):
            _copy_runtime_entry(entry, snapshot / entry.name)
    scripts = snapshot / "venv-bin"
    scripts.mkdir()
    for name in MANAGED_CONSOLE_SCRIPTS:
        entry = install_dir / "venv" / "bin" / name
        if entry.exists() or entry.is_symlink():
            _copy_runtime_entry(entry, scripts / name)
    return snapshot


def _restore_installed_runtime_package(install_dir: Path, snapshot: Path) -> None:
    """Restore pre-update MCD venv entries without a project tree."""
    site_dir_file = snapshot / "site-dir"
    site_dir = (
        Path(site_dir_file.read_text(encoding="utf-8").strip())
        if site_dir_file.is_file()
        else _site_dir(_venv_python(install_dir))
    )
    if not site_dir.is_dir():
        raise BridgeError(f"managed venv site-packages missing during rollback: {site_dir}")
    for entry in sorted(site_dir.iterdir(), key=lambda item: item.name):
        if _is_agent_runtime_entry(entry):
            _remove_runtime_entry(entry)
    for entry in sorted(snapshot.iterdir(), key=lambda item: item.name):
        if entry.name not in {"site-dir", "venv-bin"}:
            _copy_runtime_entry(entry, site_dir / entry.name)
    scripts = snapshot / "venv-bin"
    if scripts.is_dir():
        for name in MANAGED_CONSOLE_SCRIPTS:
            destination = install_dir / "venv" / "bin" / name
            _remove_runtime_entry(destination)
            if (scripts / name).exists() or (scripts / name).is_symlink():
                _copy_runtime_entry(scripts / name, destination)


def _activation_journal(install_dir: Path) -> Path:
    return install_dir / "var" / "updates" / "runtime-activation.json"


def _flush_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _flush_tree(root: Path) -> None:
    for path in root.rglob("*"):
        if path.is_file() and not path.is_symlink():
            with path.open("rb") as handle:
                os.fsync(handle.fileno())
    for path in sorted(root.rglob("*"), reverse=True):
        if path.is_dir() and not path.is_symlink():
            _flush_directory(path)
    _flush_directory(root)


def _write_durable(path: Path, data: bytes, mode: int = 0o600) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}-", delete=False) as handle:
        temporary = Path(handle.name)
        try:
            os.fchmod(handle.fileno(), mode)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(temporary, path)
            _flush_directory(path.parent)
        finally:
            temporary.unlink(missing_ok=True)


def _activation_path(root: Path, value: str, prefix: str = "") -> Path:
    path = root / value
    if path.resolve().parent != root or path.name != value or not value.startswith(prefix):
        raise BridgeError("runtime activation journal path is invalid")
    return path


def _prepare_activation_journal(
    install_dir: Path, *, config: Path, systemd_path: Path | None, package_snapshot: Path,
    stage: Path, previous_runtime: Path, target: str, barrier_created: bool,
) -> dict[str, Any]:
    journal_path = _activation_journal(install_dir)
    if journal_path.exists() or not config.is_relative_to(install_dir / "etc"):
        raise BridgeError("runtime activation journal or configuration is not eligible")
    updates = journal_path.parent
    records = Path(tempfile.mkdtemp(prefix="activation-snapshot-", dir=updates))
    runtime = install_dir / "runtime"
    try:
        for name, path in {
            "config": config,
            "state": install_dir / "var" / STATE_NAME,
            "dropin": systemd_path,
            "receipt": install_dir / "var" / RECEIPT_NAME,
        }.items():
            if path is not None and path.is_file():
                _write_durable(records / name, path.read_bytes(), path.stat().st_mode & 0o777)
        _flush_tree(package_snapshot)
        _flush_directory(updates)
        journal = {
            "schema": "mcd-runtime-activation-v1", "phase": "prepared", "target": target,
            "config": config.relative_to(install_dir / "etc").as_posix(),
            "dropin": str(systemd_path) if systemd_path else None,
            "stage": stage.name, "previous_runtime": previous_runtime.name,
            "had_runtime": runtime.exists() or runtime.is_symlink(),
            "package_snapshot": package_snapshot.name, "records": records.name,
            "barrier_created": barrier_created,
        }
        _write_durable(journal_path, json.dumps(journal, sort_keys=True).encode())
        return journal
    except Exception:
        if not journal_path.exists():
            shutil.rmtree(records, ignore_errors=True)
        raise


def _recover_activation_locked(install_dir: Path, systemd_dir: Path, service_name: str) -> dict[str, Any]:
    journal_path = _activation_journal(install_dir)
    if not journal_path.exists():
        pause = _pause_path(install_dir)
        if pause.is_file() and not pause.is_symlink() and pause.read_bytes() == DURABLE_PAUSE_MARKER:
            pause.unlink()
            _flush_directory(pause.parent)
            return {"status": "discarded_unstarted_activation"}
        return {"status": "idle"}
    journal = json.loads(journal_path.read_text(encoding="utf-8"))
    phase = journal.get("phase")
    if journal.get("schema") != "mcd-runtime-activation-v1" or phase not in {"prepared", "committed", "restored"}:
        raise BridgeError("runtime activation journal is invalid")
    updates = journal_path.parent
    previous_runtime = _activation_path(updates, journal["previous_runtime"], "runtime.prev-bridge-")
    stage = _activation_path(updates, journal["stage"], "runtime.next-bridge-")
    package_snapshot = _activation_path(updates, journal["package_snapshot"], "installed-runtime-")
    records = _activation_path(updates, journal["records"], "activation-snapshot-")
    if phase == "prepared":
        config = (install_dir / "etc" / journal["config"]).resolve()
        dropin = _systemd_dropin_path(systemd_dir, service_name) if journal.get("dropin") else None
        if (not config.is_relative_to(install_dir / "etc")
                or (dropin is not None and str(dropin) != journal["dropin"])):
            raise BridgeError("runtime activation journal does not match the installed unit")
        site_dir = Path((package_snapshot / "site-dir").read_text().strip()).resolve()
        if not site_dir.is_relative_to(install_dir / "venv") or not (records / "config").is_file():
            raise BridgeError("runtime activation snapshot is invalid")
        runtime = install_dir / "runtime"
        if previous_runtime.exists() or previous_runtime.is_symlink():
            _remove_runtime_entry(runtime)
            os.replace(previous_runtime, runtime)
            _flush_directory(runtime.parent)
            _flush_directory(updates)
        elif not journal["had_runtime"] and not stage.exists():
            _remove_runtime_entry(runtime)
            _flush_directory(runtime.parent)
        _restore_installed_runtime_package(install_dir, package_snapshot)
        _flush_installed_packages(site_dir)
        _flush_console_scripts(install_dir)
        for name, path in {
            "config": config,
            "state": install_dir / "var" / STATE_NAME,
            "receipt": install_dir / "var" / RECEIPT_NAME,
            "dropin": dropin,
        }.items():
            if path is None:
                continue
            original = records / name
            if original.is_file():
                path.parent.mkdir(parents=True, exist_ok=True)
                _write_durable(path, original.read_bytes(), original.stat().st_mode & 0o777)
            elif path.exists():
                path.unlink()
                _flush_directory(path.parent)
        phase = "restored"
        _write_durable(journal_path, json.dumps({**journal, "phase": phase}, sort_keys=True).encode())
    for path in (stage, previous_runtime, package_snapshot, records):
        _remove_runtime_entry(path)
    pause = _pause_path(install_dir)
    if journal["barrier_created"] and pause.is_file() and not pause.is_symlink() and pause.read_bytes() == DURABLE_PAUSE_MARKER:
        pause.unlink()
        _flush_directory(pause.parent)
    result = {"status": "rolled_back" if phase == "restored" else "committed", "target": journal["target"]}
    if phase == "restored":
        _write_durable(install_dir / "var" / "runtime-recovery-receipt.json", json.dumps(result, sort_keys=True).encode())
    journal_path.unlink()
    _flush_directory(updates)
    return result


def _flush_installed_packages(site_dir: Path) -> None:
    for path in site_dir.iterdir():
        if _is_agent_runtime_entry(path) and not path.is_symlink():
            if path.is_dir():
                _flush_tree(path)
            elif path.is_file():
                with path.open("rb") as handle:
                    os.fsync(handle.fileno())
    _flush_directory(site_dir)


def _flush_console_scripts(install_dir: Path) -> None:
    directory = install_dir / "venv" / "bin"
    if directory.is_dir():
        for name in MANAGED_CONSOLE_SCRIPTS:
            path = directory / name
            if path.is_file() and not path.is_symlink():
                with path.open("rb") as handle:
                    os.fsync(handle.fileno())
        _flush_directory(directory)


def recover_pending_activation(install_dir: Path, systemd_dir: Path, service_name: str) -> dict[str, Any]:
    if not _activation_journal(install_dir).exists() and not _pause_path(install_dir).is_file():
        return {"status": "idle"}
    with _exclusive_lock(install_dir / "var" / "mcd-self-update.lock"), _exclusive_lock(_pause_lock_path(install_dir)):
        return _recover_activation_locked(install_dir, systemd_dir, service_name)


def _install_runtime(install_dir: Path, stage: Path, manifest: dict[str, Any], *,
                     custom_cache_dir: Path | None = None) -> dict[str, Any]:
    if (manifest.get("universal_workload_resource_ref") is not None
            or manifest.get("dependency_wheelhouse") is not None or manifest.get("component_wheels") is not None):
        _validate_manifest(stage)
    if manifest.get("universal_workload_resource_ref") is not None:
        if custom_cache_dir is None:
            raise BridgeError("selected universal resource requires explicit custom cache directory")
    python = _venv_python(install_dir)
    requirements = stage / str(manifest["requirements"])
    wheel = stage / str(manifest["wheel"])
    metadata_name = _wheel_distribution_metadata_name(wheel)
    wheelhouse = _runtime_dependency_wheelhouse(stage, manifest)
    components = _runtime_component_wheels(stage, manifest)
    dependency_options = (["--no-index", "--find-links", str(wheelhouse), "--only-binary=:all:"]
                          if wheelhouse is not None else [])
    _run([str(python), "-m", "pip", "--version"])
    _run(
        [
            str(python),
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "--no-input",
            *dependency_options,
            "-r",
            str(requirements),
        ],
        cwd=Path("/"),
    )
    site_dir = _site_dir(python)
    removed_metadata = _remove_agent_distribution_metadata(site_dir, preserve_records=True)
    removed_hooks = _remove_agent_shadow_hooks(site_dir, install_dir / "src")
    if manifest.get("runtime_layout") == SCHEDULER_CORE_LAYOUT:
        customization = site_dir / "sitecustomize.py"
        if (customization.exists() or customization.is_symlink()) and not _is_agent_runtime_entry(customization):
            raise BridgeError("managed Python environment has unrelated site customization")
        # The previous MCD distribution can own provider files and wrappers.
        # Remove that RECORD before installing either successor distribution.
        if not any(site_dir.glob("mcd_runtime_provider-*.dist-info")):
            _run([str(python), "-m", "pip", "uninstall", "-y", "mcd-agent", "mcd-scheduler-core"], cwd=Path("/"))
    _run(
        [
            str(python),
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "--no-input",
            "--no-cache-dir",
            "--no-deps",
            "--force-reinstall",
            str(wheel),
            *(str(path) for _, _, _, path in components),
        ],
        cwd=Path("/"),
    )
    removed_metadata.extend(_remove_agent_distribution_metadata(site_dir, keep=metadata_name))
    component_versions = {}
    for distribution, module, version, _ in components:
        probe_component = _run(
            [str(python), "-I", "-c",
             "import importlib, importlib.metadata, json, sys; "
             "print(json.dumps([importlib.metadata.version(sys.argv[1]), importlib.import_module(sys.argv[2]).__file__]))",
             distribution, module],
            cwd=Path("/"),
        )
        observed, module_file = json.loads(probe_component.stdout)
        if observed != version or Path(module_file).resolve() != site_dir.resolve() / module / "__init__.py":
            raise BridgeError("installed runtime component does not match its pin")
        component_versions[distribution] = observed
    if manifest.get("runtime_layout") == SCHEDULER_CORE_LAYOUT:
        _run([str(python), "-I", "-m", "mcd_scheduler_core", "--provider", "mautic", "--check-provider"], cwd=Path("/"))
        installed_core = site_dir / "mcd_scheduler_core" / "runtime.py"
        if _sha256(installed_core) != manifest["payload_sha256"]["mcd_scheduler_core/runtime.py"]:
            raise BridgeError("installed scheduler core does not match its pin")
    expected = str(manifest.get("version") or "").strip()
    manifest_payload = manifest.get("payload_sha256") if isinstance(manifest.get("payload_sha256"), dict) else {}
    expected_cleanup_sha = str(manifest_payload.get("mcd_agent/empty_leads_cleanup.py") or "").strip().lower()
    if expected_cleanup_sha:
        probe = _install_runtime_probe(
            install_dir,
            expected,
            expected_cleanup_sha256=expected_cleanup_sha,
        )
    else:
        probe = _install_runtime_probe(install_dir, expected)
    package_version = probe["metadata_version"]
    imported_version = probe["imported_version"]
    imported_path = probe["imported_path"]
    expected_path = (site_dir / "mcd_agent" / "__init__.py").resolve()
    if package_version != expected or imported_version != expected:
        raise BridgeError(
            f"installed runtime version mismatch expected={expected} metadata={package_version} imported={imported_version}"
        )
    if Path(imported_path).resolve() != expected_path:
        raise BridgeError(f"installed runtime path mismatch expected={expected_path} imported={imported_path}")
    if manifest.get("universal_workload_resource_ref") is not None:
        _run([str(python), "-I", "-c",
              "import sys;from mcd_agent.universal_workload import preseed_runtime_workload_resources;"
              "preseed_runtime_workload_resources(runtime_dir=sys.argv[1],cache_dir=sys.argv[2],"
              "expected_manifest_sha256=sys.argv[3])",
              str(stage), str(custom_cache_dir), _sha256(stage / MANIFEST_NAME)], cwd=Path("/"))
    return {
        "package_version": package_version,
        "imported_version": imported_version,
        "imported_path": str(Path(imported_path).resolve()),
        "site_dir": str(site_dir.resolve()),
        **({"component_versions": component_versions} if components else {}),
        **{
            key: value
            for key, value in probe.items()
            if key.startswith("cleanup_")
        },
        "removed_metadata": json.dumps(removed_metadata, ensure_ascii=True),
        "removed_shadow_hooks": json.dumps(removed_hooks, ensure_ascii=True),
    }


def _merge_toml(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge_toml(dict(merged[key]), value)
        else:
            merged[key] = value
    return merged


def _runtime_config_snapshot(
    config: Path,
    seen: set[Path] | None = None,
    forbidden_default_root: Path | None = None,
) -> dict[str, Any]:
    resolved = config.resolve()
    visited = seen if seen is not None else set()
    if resolved in visited:
        raise BridgeError(f"config include cycle detected: {resolved}")
    visited.add(resolved)
    try:
        payload = tomllib.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise BridgeError(f"cannot parse declared config file {resolved}: {exc}") from exc
    merged: dict[str, Any] = {}
    include = payload.get("include") if isinstance(payload, dict) else None
    files = include.get("files", []) if isinstance(include, dict) else []
    if not isinstance(files, list) or any(not isinstance(item, str) or not item.strip() for item in files):
        raise BridgeError(f"include.files must be a string array in {resolved}")
    for raw in files:
        child = Path(raw)
        if not child.is_absolute():
            child = resolved.parent / child
        child = child.resolve()
        if not child.is_file():
            if forbidden_default_root is not None and (
                child.parent == forbidden_default_root.resolve()
                and child.name in {"mcd-agent.system.example.toml", "mcd-agent.operator.example.toml"}
            ):
                continue
            raise BridgeError(f"declared include file is missing: {child}")
        merged = _merge_toml(
            merged,
            _runtime_config_snapshot(child, visited, forbidden_default_root),
        )
    result = _merge_toml(merged, payload)
    visited.remove(resolved)
    return result


def _slug(value: Any, fallback: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]+", "-", str(value or "").strip()).strip("-") or fallback


def _backup_lease_held_by(path: Path, owner_pid: int) -> bool:
    """Verify the updater still holds this exact exclusive flock during postinst."""
    try:
        proc = Path("/proc") / str(owner_pid)
        expected = path.stat()
        if owner_pid < 2 or proc.stat().st_uid != 0:
            return False
        for fd in (proc / "fd").iterdir():
            try:
                current = fd.stat()
                if (current.st_dev, current.st_ino) != (expected.st_dev, expected.st_ino):
                    continue
                info = (proc / "fdinfo" / fd.name).read_text()
            except FileNotFoundError:
                continue
            if any(line.startswith("lock:") and line.split()[2:6] == [
                "FLOCK", "ADVISORY", "WRITE", str(owner_pid),
            ] for line in info.splitlines()):
                return True
    except OSError:
        return False
    return False


@contextmanager
def _backup_activation_guard(
    install_dir: Path, config: Path, *, owner_pid: int | None = None,
) -> Iterator[None]:
    """Hold the backup provider's own leases until the package switch ends."""
    if fcntl is None:
        raise BridgeError("POSIX flock is required for the backup activation guard")
    snapshot = _runtime_config_snapshot(config, forbidden_default_root=install_dir / "src" / "etc")
    backup = snapshot.get("backup") if isinstance(snapshot.get("backup"), dict) else {}
    cluster_backup = backup.get("cluster") if isinstance(backup.get("cluster"), dict) else {}
    cluster = snapshot.get("cluster") if isinstance(snapshot.get("cluster"), dict) else {}
    runtime = snapshot.get("runtime") if isinstance(snapshot.get("runtime"), dict) else {}
    lock_dir = install_dir / Path(str(backup.get("lock_dir", "/opt/mcd/var/locks")))
    host_name = str(backup.get("host_name") or "").strip() or socket.gethostname().strip() or "host"
    lock_paths = [lock_dir / f"backup-{_slug(host_name, 'host')}.lock"]
    cluster_enabled = bool(cluster_backup.get("enabled", False))
    cluster_name = (
        str(runtime.get("cluster_name", cluster.get("name")) or "").strip()
        or str(runtime.get("cluster_id", cluster.get("id")) or "").strip()
        or str(backup.get("instance_name") or "").strip()
        or host_name
    ).strip("/") or "cluster"
    if cluster_enabled:
        cluster_slug = _slug(cluster_name, "cluster")
        lock_paths.extend(
            lock_dir / f"backup-cluster-{cluster_slug}-{name}.lock"
            for name in ("local-full", "local-incremental", "files", "offsite")
        )
    with ExitStack() as locks:
        for path in lock_paths:
            if owner_pid is not None:
                if not _backup_lease_held_by(path, owner_pid):
                    raise BackupInProgress("MCD update deferred: inherited backup lease is missing")
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            handle = locks.enter_context(path.open("a+", encoding="utf-8"))
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise BackupInProgress("MCD update deferred: backup lock is active") from exc
        if cluster_enabled and Path("/proc").is_dir():
            mount_base = Path(str(backup.get("mount_base_dir") or "/opt/mcd/var/backup/mounts"))
            marker = f"{mount_base / _slug(host_name, 'host')}/backup/{cluster_name}/daily/.incomplete-"
            for entry in Path("/proc").iterdir():
                if not entry.name.isdigit():
                    continue
                try:
                    cmdline = (entry / "cmdline").read_bytes().replace(b"\x00", b" ").decode("utf-8", "replace")
                except OSError:
                    continue
                if marker in cmdline:
                    raise BackupInProgress("MCD update deferred: offsite backup is active")
        yield


_PROFILE_AUTHORITY_SCHEMA = "mcd-profile-authority-probe-v1"
_PROFILE_SELECTION_FILE = "hardware-profile-selection.json"


def _profile_strip_toml_comment(line: str) -> str:
    quote = ""
    escaped = False
    for index, char in enumerate(line):
        if quote == '"':
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quote = ""
        elif quote == "'":
            if char == "'":
                quote = ""
        elif char in {'"', "'"}:
            quote = char
        elif char == "#":
            return line[:index]
    if quote:
        raise BridgeError("unterminated string while reading include.files")
    return line


def _profile_array_depth(value: str) -> int:
    depth = 0
    quote = ""
    escaped = False
    for char in value:
        if quote == '"':
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quote = ""
        elif quote == "'":
            if char == "'":
                quote = ""
        elif char in {'"', "'"}:
            quote = char
        elif char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
            if depth < 0:
                raise BridgeError("malformed include.files array")
    if quote:
        raise BridgeError("unterminated string in include.files array")
    return depth


def _profile_include_files_raw(config: Path) -> list[str]:
    try:
        text = config.read_text(encoding="utf-8")
    except OSError as exc:
        raise BridgeError(f"cannot read declared config file {config}: {exc}") from exc
    section = ""
    value_parts: list[str] | None = None
    values: list[str] | None = None
    lines = text.splitlines()
    index = 0
    while index < len(lines):
        clean = _profile_strip_toml_comment(lines[index]).strip()
        index += 1
        if not clean:
            continue
        if clean.startswith("["):
            match = re.fullmatch(
                r"(?:\[\s*([A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*)\s*\]|"
                r"\[\[\s*([A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*)\s*\]\])",
                clean,
            )
            if not match:
                raise BridgeError(f"malformed TOML section in {config}")
            section = match.group(1) or match.group(2)
            continue
        if section != "include":
            continue
        if "=" not in clean:
            raise BridgeError(f"malformed include declaration in {config}")
        key, first_value = clean.split("=", 1)
        if key.strip() != "files":
            continue
        if value_parts is not None:
            raise BridgeError(f"duplicate include.files declaration in {config}")
        value_parts = [first_value.strip()]
        depth = _profile_array_depth(value_parts[0])
        while depth > 0 and index < len(lines):
            value_parts.append(_profile_strip_toml_comment(lines[index]).strip())
            index += 1
            depth = _profile_array_depth("\n".join(value_parts))
        if depth != 0:
            raise BridgeError(f"unterminated include.files array in {config}")
        try:
            parsed = ast.literal_eval("\n".join(value_parts))
        except (SyntaxError, ValueError) as exc:
            raise BridgeError(f"malformed include.files value in {config}") from exc
        if not isinstance(parsed, list) or any(not isinstance(item, str) or not item.strip() for item in parsed):
            raise BridgeError(f"include.files must be a non-empty-string array in {config}")
        values = [item.strip() for item in parsed]
    if value_parts is None:
        return []
    return values or []


def _profile_include_files(config: Path) -> list[Path]:
    return [
        (config.parent / item).resolve() if not Path(item).is_absolute() else Path(item).resolve()
        for item in _profile_include_files_raw(config)
    ]


def _profile_config_files(config: Path, *, require_existing: bool = True) -> list[dict[str, Any]]:
    if not config.is_file():
        raise BridgeError(f"declared config file is missing: {config}")
    files: list[dict[str, Any]] = []
    seen: set[Path] = set()

    def visit(path: Path) -> None:
        resolved = path.resolve()
        if resolved in seen:
            return
        seen.add(resolved)
        files.append({"path": str(resolved), "exists": resolved.is_file()})
        for child in _profile_include_files(resolved):
            if not child.is_file():
                files.append({"path": str(child), "exists": False})
                seen.add(child)
                if require_existing:
                    raise BridgeError(f"declared include file is missing: {child}")
                continue
            visit(child)

    visit(config)
    return files


def _profile_mutable_config_path(config: Path) -> Path:
    direct = _profile_include_files(config)
    existing = [path for path in direct if path.is_file()]
    return existing[-1] if existing else config


def _capture_profile_authority(install_dir: Path, config: Path) -> dict[str, Any]:
    """Capture profile authority without a co-transported probe sidecar."""
    # A source-free runtime can inherit exact legacy /opt/mcd/src include
    # declarations from the migration that retired that tree.  Capture those
    # missing paths as evidence; the verified successor runtime must repair
    # them before service restart.
    files = _profile_config_files(config, require_existing=False)
    selection_path = install_dir / "var" / _PROFILE_SELECTION_FILE
    exists = selection_path.is_file()
    raw = selection_path.read_bytes() if exists else b""
    return {
        "schema": _PROFILE_AUTHORITY_SCHEMA,
        "read_only": True,
        "capture_phase": "pre_runtime_install",
        "install_dir": str(install_dir),
        "config_path": str(config),
        "config_mutable_path": str(_profile_mutable_config_path(config)),
        "config_files": files,
        "selection_path": str(selection_path),
        "selection_exists": exists,
        "selection_sha256": _sha256(selection_path) if exists else "",
        "selection_bytes_base64": base64.b64encode(raw).decode("ascii"),
    }


def _declared_profile_name(path: Path) -> str:
    """Read only the literal [profile].name needed for package closure admission."""
    if not path.is_file():
        return ""
    section = ""
    selected = ""
    for raw in path.read_text(encoding="utf-8").splitlines():
        clean = _profile_strip_toml_comment(raw).strip()
        if not clean:
            continue
        if clean.startswith("["):
            match = re.fullmatch(r"\[\s*([A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*)\s*\]", clean)
            section = match.group(1) if match else ""
            continue
        if section != "profile" or "=" not in clean:
            continue
        key, value = clean.split("=", 1)
        if key.strip() != "name":
            continue
        try:
            parsed = ast.literal_eval(value.strip())
        except (SyntaxError, ValueError) as exc:
            raise BridgeError(f"malformed profile.name in {path}") from exc
        if not isinstance(parsed, str):
            raise BridgeError(f"profile.name must be a string in {path}")
        selected = parsed.strip().lower()
    return selected


def _effective_declared_profile_name(config: Path) -> str:
    selected = ""
    seen: set[Path] = set()

    def visit(path: Path) -> None:
        nonlocal selected
        resolved = path.resolve()
        if resolved in seen or not resolved.is_file():
            return
        seen.add(resolved)
        selected = _declared_profile_name(resolved) or selected
        for child in _profile_include_files(resolved):
            visit(child)

    visit(config)
    return selected


def _require_runtime_profile_closure(config: Path, manifest: dict[str, Any]) -> str:
    selected = _effective_declared_profile_name(config)
    if selected not in {"", "custom"} and manifest.get("universal_workload_resource_ref") is None:
        raise BridgeError(
            "named workload profile requires a runtime package with universal_workload_resource_ref"
        )
    return selected


def _migrate_runtime_config_includes(config: Path, install_dir: Path, runtime_dir: Path) -> dict[str, Any]:
    """Point exact managed legacy defaults at the verified runtime payload."""
    text = config.read_text(encoding="utf-8")
    before_sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest()
    legacy_root = (install_dir / "src" / "etc").resolve()
    runtime_root = (runtime_dir / "etc").resolve()
    allowed = {"mcd-agent.system.example.toml", "mcd-agent.operator.example.toml"}
    replacements: list[tuple[str, str]] = []
    for raw, resolved in zip(
        _profile_include_files_raw(config),
        _profile_include_files(config),
        strict=True,
    ):
        if resolved.parent != legacy_root or resolved.name not in allowed:
            continue
        successor = runtime_root / resolved.name
        if not successor.is_file() or successor.is_symlink():
            raise BridgeError(f"successor runtime include is missing: {successor}")
        replacement = str(successor) if Path(raw).is_absolute() else os.path.relpath(successor, config.parent)
        replacements.append((raw, replacement))

    updated = text
    for old, new in replacements:
        double_old = json.dumps(old)
        single_old = "'" + old.replace("'", "\\'") + "'"
        if double_old in updated:
            updated = updated.replace(double_old, json.dumps(new))
        elif single_old in updated:
            updated = updated.replace(single_old, "'" + new.replace("'", "\\'") + "'")
        else:
            raise BridgeError(f"cannot rewrite declared legacy include without changing unrelated config: {old}")

    if updated != text:
        mode = config.stat().st_mode & 0o777
        staged = config.with_name(f".{config.name}.runtime-includes-{os.getpid()}.tmp")
        staged.write_text(updated, encoding="utf-8")
        os.chmod(staged, mode)
        os.replace(staged, config)
    _profile_config_files(config, require_existing=True)
    return {
        "changed": updated != text,
        "replacements": [{"from": old, "to": new} for old, new in replacements],
        "before_sha256": before_sha256,
        "after_sha256": _sha256(config),
    }


def _pause_path(install_dir: Path) -> Path:
    return install_dir / "var" / "scheduler.pause"


def _pause_lock_path(install_dir: Path) -> Path:
    return install_dir / "var" / "scheduler.pause.lock"


@contextmanager
def _exclusive_lock(path: Path) -> Iterator[Any]:
    if fcntl is None:
        raise BridgeError("POSIX flock is required for the runtime bridge")
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+", encoding="utf-8")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        handle.close()
        raise ActivationBusy(f"MCD update deferred: update lease is active: {path}") from exc
    except OSError:
        handle.close()
        raise
    try:
        yield handle
    finally:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


@contextmanager
def _scheduler_barrier(install_dir: Path, *, durable: bool = False) -> Iterator[bool]:
    pause = _pause_path(install_dir)
    lock = _pause_lock_path(install_dir)
    with _exclusive_lock(lock):
        existed = pause.exists()
        if not existed:
            pause.parent.mkdir(parents=True, exist_ok=True)
            if durable:
                _write_durable(pause, DURABLE_PAUSE_MARKER)
            else:
                pause.write_text("mcd-runtime-bootstrap\n", encoding="utf-8")
        try:
            yield not existed
        finally:
            if not existed:
                pause.unlink(missing_ok=True)


def _state_read(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return raw if isinstance(raw, dict) else {}


def _state_write(path: Path, payload: dict[str, Any]) -> None:
    temporary = path.with_name(f".{path.name}.bridge-{os.getpid()}.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=True, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def _systemd_dropin_path(systemd_dir: Path, service_name: str) -> Path:
    return systemd_dir / f"{service_name}.service.d" / SERVICE_DROPIN_NAME


def _systemd_dropin_content(install_dir: Path, config: Path | None = None) -> str:
    content = f"[Service]\nWorkingDirectory={install_dir}\nKillMode=process\n"
    if config is not None:
        def quote(value: Path) -> str:
            return json.dumps(str(value).replace("%", "%%"), ensure_ascii=False)

        content += (
            "ExecStart=\n"
            f"ExecStart={quote(install_dir / 'venv' / 'bin' / 'python')} -I -m mcd_scheduler_core "
            f"--provider mautic --config {quote(config)}\n"
        )
    return content


def _write_systemd_dropin(
    systemd_dir: Path, service_name: str, install_dir: Path, *, config: Path | None = None,
) -> tuple[Path, bytes | None]:
    path = _systemd_dropin_path(systemd_dir, service_name)
    previous = path.read_bytes() if path.exists() else None
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_durable(path, _systemd_dropin_content(install_dir, config).encode(), 0o644)
    return path, previous


def _restore_dropin(path: Path, previous: bytes | None) -> None:
    if previous is None:
        path.unlink(missing_ok=True)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(previous)


def _systemd_reload(systemctl: str) -> None:
    _run([systemctl, "daemon-reload"], cwd=Path("/"))


def _restart_and_health(systemctl: str, service_name: str, timeout_sec: int) -> dict[str, Any]:
    _run([systemctl, "restart", service_name], cwd=Path("/"), timeout_sec=max(30, timeout_sec))
    deadline = time.monotonic() + max(10, timeout_sec)
    while time.monotonic() < deadline:
        active = _run([systemctl, "is-active", "--quiet", service_name], cwd=Path("/"), check=False)
        if active.returncode == 0:
            show = _run(
                [systemctl, "show", service_name, "--property=MainPID", "--property=ActiveState", "--value"],
                cwd=Path("/"),
                check=False,
            )
            values = [line.strip() for line in (show.stdout or "").splitlines() if line.strip()]
            return {"active": True, "main_pid": values[0] if values else "", "show": values}
        time.sleep(1)
    raise BridgeError(f"MCD service did not become active: {service_name}")


def _scheduler_status(install_dir: Path, config: Path) -> dict[str, Any] | None:
    if not config.is_file():
        return None
    python = _venv_python(install_dir)
    proc = _run(
        # ``mcd_agent.cli`` is the implementation module and deliberately has
        # no module-level ``__main__`` dispatch.  Calling it with ``-m`` can
        # therefore exit successfully without emitting JSON, which makes a
        # live bridge receipt report ``invalid_json`` even though the probe
        # never ran.  Use the shipped entry point so the receipt observes the
        # actual scheduler state.
        [str(python), "-m", "mcd_agent", "scheduler", "--config", str(config), "status", "--verbose", "--json"],
        cwd=install_dir,
        check=False,
    )
    if proc.returncode != 0:
        return {"status": "probe_failed", "returncode": proc.returncode}
    try:
        payload = json.loads((proc.stdout or "").strip())
    except Exception:
        return {"status": "invalid_json"}
    return payload if isinstance(payload, dict) else {"status": "invalid_payload"}


def _write_receipt(install_dir: Path, payload: dict[str, Any]) -> Path:
    path = install_dir / "var" / "runtime-bootstrap-receipt.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=True, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)
    return path


def _successful_replay(
    install_dir: Path,
    archive_sha256: str,
    expected_target: str,
) -> dict[str, Any] | None:
    """Return a fresh readback for an already completed exact candidate.

    MCC transport can replay a command after an SSH timeout.  Once the
    bridge has written a successful receipt, the same immutable archive must
    be a read-only acknowledgement rather than a second install.  A missing
    or inconsistent receipt falls through to the normal fail-closed path.
    """
    receipt_path = install_dir / "var" / "runtime-bootstrap-receipt.json"
    if not receipt_path.is_file():
        return None
    try:
        payload = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("schema") != RECEIPT_SCHEMA:
        return None
    if payload.get("status") != "success":
        return None
    if str(payload.get("archive_sha256") or "").lower() != archive_sha256.lower():
        return None
    target = str(payload.get("target") or "").strip()
    if not target or (expected_target and target != expected_target):
        return None
    if (install_dir / "src").exists():
        return None
    source_manifest = install_dir / "runtime" / MANIFEST_NAME
    if not source_manifest.is_file():
        return None
    try:
        manifest = json.loads(source_manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(manifest, dict) or str(manifest.get("version") or "").strip() != target:
        return None
    manifest_payload = manifest.get("payload_sha256") if isinstance(manifest.get("payload_sha256"), dict) else {}
    expected_cleanup_sha = str(manifest_payload.get("mcd_agent/empty_leads_cleanup.py") or "").strip().lower()
    try:
        if expected_cleanup_sha:
            readback = _install_runtime_probe(
                install_dir,
                target,
                expected_cleanup_sha256=expected_cleanup_sha,
            )
        else:
            readback = _install_runtime_probe(install_dir, target)
    except Exception:  # noqa: BLE001 - stale/incomplete state must use normal guarded flow
        return None
    replay = dict(payload)
    replay["idempotent_replay"] = True
    replay["replayed_at"] = datetime.now(timezone.utc).isoformat()
    replay["readback"] = readback
    return replay


def _same_version_pinned_rebuild_allowed(
    args: argparse.Namespace,
    *,
    original_dir: Path,
    runtime_dir: Path,
    current_manifest: Path,
    staged_manifest: Path,
    current_version: str,
    target_version: str,
) -> bool:
    """Admit only an explicit, fully pinned runtime-to-runtime DEV rebuild."""
    if not bool(getattr(args, "allow_same_version_rebuild", False)):
        return False
    if original_dir != runtime_dir or not current_manifest.is_file():
        raise BridgeError("same-version rebuild requires an active runtime-only layout")
    if _version_key(target_version) != _version_key(current_version):
        raise BridgeError("same-version rebuild flag is valid only for an equal runtime version")
    expected_target = str(getattr(args, "expected_target", "") or "").strip()
    expected_archive = str(getattr(args, "expected_archive_sha256", "") or "").strip().lower()
    expected_manifest = str(getattr(args, "expected_manifest_sha256", "") or "").strip().lower()
    if expected_target != target_version or not re.fullmatch(r"[0-9a-f]{64}", expected_archive):
        raise BridgeError("same-version rebuild requires exact target and archive pins")
    if not re.fullmatch(r"[0-9a-f]{64}", expected_manifest):
        raise BridgeError("same-version rebuild requires an exact manifest pin")
    staged_sha = _sha256(staged_manifest).lower()
    if staged_sha != expected_manifest:
        raise BridgeError(
            f"runtime manifest SHA mismatch expected={expected_manifest} actual={staged_sha}"
        )
    if _sha256(current_manifest).lower() == staged_sha:
        raise BridgeError("same-version rebuild is already active but has no matching success receipt")
    return True


def _installed_distribution_version(install_dir: Path) -> str:
    """Read one valid installed dist-info record without importing code."""
    site_dir = _site_dir(_venv_python(install_dir))
    versions: set[str] = set()
    for metadata in sorted(site_dir.glob("mcd_agent-*.dist-info/METADATA")):
        try:
            fields: dict[str, str] = {}
            for line in metadata.read_text(encoding="utf-8").splitlines():
                if ":" in line:
                    key, value = line.split(":", 1)
                    fields.setdefault(key.strip().lower(), value.strip())
        except OSError:
            continue
        name = re.sub(r"[-_.]+", "-", fields.get("name", "")).lower()
        version = fields.get("version", "").strip()
        if name == "mcd-agent" and version:
            versions.add(version)
    if len(versions) != 1:
        raise BridgeError(f"installed MCD distribution identity is ambiguous: {sorted(versions)}")
    return versions.pop()


def _remove_forbidden_production_tree(path: Path) -> bool:
    if not path.exists() and not path.is_symlink():
        return False
    if path.is_symlink() or not path.is_dir():
        path.unlink(missing_ok=True)
    else:
        shutil.rmtree(path)
    return True


def _preserve_runtime_cache(source_dir: Path, destination_dir: Path) -> list[str]:
    """Carry mutable, independently verified artifact caches across the swap."""
    preserved: list[str] = []
    for name in sorted(MUTABLE_RUNTIME_CACHE_DIRECTORIES):
        source = source_dir / name
        if not source.exists() and not source.is_symlink():
            continue
        if source.is_symlink() or not source.is_dir():
            raise BridgeError(f"runtime mutable cache path is invalid: {name}")
        for candidate in source.rglob("*"):
            if candidate.is_symlink():
                raise BridgeError(f"runtime mutable cache contains a symlink: {name}")
        destination = destination_dir / name
        if destination.exists() or destination.is_symlink():
            raise BridgeError(f"runtime package collides with mutable cache directory: {name}")
        shutil.copytree(source, destination, symlinks=False)
        preserved.append(name)
    return preserved


def bridge(args: argparse.Namespace) -> dict[str, Any]:
    install_dir = Path(args.install_dir).resolve()
    archive = Path(args.archive).resolve()
    config = Path(args.config or (install_dir / "etc" / "mcd.toml")).resolve()
    systemd_dir = Path(args.systemd_dir).resolve()
    journal_path = _activation_journal(install_dir)
    durable_recovery = bool(getattr(args, "durable_recovery", False) or (install_dir / "libexec" / "mcd_runtime_bootstrap.py").is_file())
    if journal_path.exists():
        raise BridgeError("pending runtime activation must be recovered before another update")
    if not archive.is_file():
        raise BridgeError(f"runtime archive not found: {archive}")
    actual_archive_sha = _sha256(archive)
    if args.expected_archive_sha256:
        if actual_archive_sha.lower() != args.expected_archive_sha256.lower():
            raise BridgeError(
                f"runtime archive SHA mismatch expected={args.expected_archive_sha256} actual={actual_archive_sha}"
            )
    replay = _successful_replay(install_dir, actual_archive_sha, str(args.expected_target or "").strip())
    if replay is not None:
        return replay
    forbidden_dir = install_dir / "src"
    runtime_dir = install_dir / "runtime"
    if durable_recovery and (runtime_dir.is_symlink() or forbidden_dir.exists() or forbidden_dir.is_symlink()):
        raise BridgeError("durable activation requires an installed runtime-only layout")
    old_runtime_version = _installed_distribution_version(install_dir)

    profile_authority = _capture_profile_authority(install_dir, config)
    config_before_bytes = config.read_bytes()

    updates_dir = install_dir / "var" / "updates"
    updates_dir.mkdir(parents=True, exist_ok=True)
    stage = updates_dir / f"runtime.next-bridge-{os.getpid()}-{time.time_ns()}"
    old_runtime = updates_dir / f"runtime.prev-bridge-{int(time.time())}-{time.time_ns()}"
    state_path = install_dir / "var" / STATE_NAME
    before_state = _state_read(state_path)
    before_state_bytes = state_path.read_bytes() if state_path.is_file() else None
    before_state_sha = _sha256(state_path) if state_path.is_file() else ""
    before_scheduler = _scheduler_status(install_dir, config)
    systemd_path: Path | None = None
    previous_dropin: bytes | None = None
    runtime_switched = False
    previous_runtime_moved = False
    manifest: dict[str, Any] = {}
    target = ""
    package_snapshot: Path | None = None
    config_migration: dict[str, Any] = {"changed": False, "replacements": []}
    companion = getattr(args, "companion_service", None)
    companion_active = not args.no_systemd and bool(companion) and _run(
        [args.systemctl, "is-active", "--quiet", companion], cwd=Path("/"), check=False,
    ).returncode == 0

    owner_pid = getattr(args, "backup_lease_owner", None)
    native_apt = getattr(args, "native_apt_activation", False)
    if native_apt and (os.geteuid() != 0 or args.no_systemd or args.sandbox
            or install_dir != Path("/opt/mcd") or owner_pid is not None
            or (install_dir / "etc/runtime-update-owner").read_text().strip() != "apt"
            or _run([args.systemctl, "show", args.service_name, "--property=ActiveState", "--value"],
                    cwd=Path("/")).stdout.strip() != "inactive"):
        raise BridgeError("native APT activation requires a stopped APT-owned scheduler")
    update_lock = nullcontext() if native_apt else _exclusive_lock(install_dir / "var" / "mcd-self-update.lock")
    with update_lock:
        if journal_path.exists():
            raise BridgeError("pending runtime activation must be recovered before another update")
        if not (args.sandbox or native_apt):
            with _backup_activation_guard(install_dir, config, owner_pid=owner_pid):
                pass
        manifest = _extract_archive(archive, stage)
        target = str(manifest.get("version") or "").strip()
        if manifest.get("component_wheels") is not None and not all((
            args.expected_target, args.expected_archive_sha256, args.expected_manifest_sha256,
        )):
            raise BridgeError("runtime component wheel set requires exact target, archive and manifest pins")
        if args.expected_target and target != args.expected_target:
            raise BridgeError(f"runtime target mismatch expected={args.expected_target} actual={target}")
        declared_profile = _require_runtime_profile_closure(config, manifest)
        if args.expected_manifest_sha256:
            actual_manifest_sha = _sha256(stage / MANIFEST_NAME)
            if actual_manifest_sha.lower() != args.expected_manifest_sha256.lower():
                raise BridgeError(
                    f"runtime manifest SHA mismatch expected={args.expected_manifest_sha256} actual={actual_manifest_sha}"
                )
        same_version_pinned_rebuild = False
        cleanup_reconcile = False
        if _version_key(target) < _version_key(old_runtime_version):
            raise BridgeError(
                f"runtime target is older than installed package: {old_runtime_version} -> {target}"
            )
        if _version_key(target) == _version_key(old_runtime_version):
            cleanup_reconcile = forbidden_dir.exists() or forbidden_dir.is_symlink()
            if cleanup_reconcile:
                expected_archive = str(getattr(args, "expected_archive_sha256", "") or "").strip().lower()
                expected_manifest = str(getattr(args, "expected_manifest_sha256", "") or "").strip().lower()
                if (
                    str(getattr(args, "expected_target", "") or "").strip() != target
                    or expected_archive != actual_archive_sha.lower()
                    or expected_manifest != _sha256(stage / MANIFEST_NAME).lower()
                ):
                    raise BridgeError("same-version cleanup requires exact target, archive and manifest pins")
                legacy_manifest = forbidden_dir / MANIFEST_NAME
                if not legacy_manifest.is_file() or _sha256(legacy_manifest).lower() != expected_manifest:
                    raise BridgeError(
                        f"runtime manifest SHA mismatch expected={expected_manifest} actual="
                        f"{_sha256(legacy_manifest).lower() if legacy_manifest.is_file() else 'missing'}"
                    )
            elif runtime_dir.is_dir():
                same_version_pinned_rebuild = _same_version_pinned_rebuild_allowed(
                    args,
                    original_dir=runtime_dir,
                    runtime_dir=runtime_dir,
                    current_manifest=runtime_dir / MANIFEST_NAME,
                    staged_manifest=stage / MANIFEST_NAME,
                    current_version=old_runtime_version,
                    target_version=target,
                )
            else:
                raise BridgeError("same-version activation requires a runtime or forbidden-tree cleanup target")

        with ExitStack() as activation:
            try:
                barrier_created = False
                if not native_apt:
                    if not args.sandbox:
                        activation.enter_context(_backup_activation_guard(install_dir, config, owner_pid=owner_pid))
                    barrier_created = activation.enter_context(_scheduler_barrier(install_dir, durable=durable_recovery))
            except (OSError, BridgeError):
                shutil.rmtree(stage, ignore_errors=True)
                raise
            activation_journal: dict[str, Any] | None = None
            try:
                package_snapshot = _snapshot_installed_runtime_package(install_dir)
                if durable_recovery:
                    activation_journal = _prepare_activation_journal(
                        install_dir, config=config, package_snapshot=package_snapshot,
                        systemd_path=None if args.no_systemd else _systemd_dropin_path(systemd_dir, args.service_name),
                        stage=stage, previous_runtime=old_runtime, target=target, barrier_created=barrier_created,
                    )
                package_result = _install_runtime(install_dir, stage, manifest, custom_cache_dir=getattr(args, "custom_cache_dir", None))
                preserved_runtime_cache = _preserve_runtime_cache(runtime_dir, stage)

                if old_runtime.exists():
                    raise BridgeError(f"rollback runtime path already exists: {old_runtime}")
                if runtime_dir.exists() or runtime_dir.is_symlink():
                    os.replace(runtime_dir, old_runtime)
                    previous_runtime_moved = True
                os.replace(stage, runtime_dir)
                runtime_switched = True
                if activation_journal:
                    _flush_directory(runtime_dir.parent)
                    _flush_directory(updates_dir)

                config_migration = _migrate_runtime_config_includes(config, install_dir, runtime_dir)

                if not args.no_systemd:
                    if manifest.get("runtime_layout") == SCHEDULER_CORE_LAYOUT:
                        systemd_path, previous_dropin = _write_systemd_dropin(
                            systemd_dir, args.service_name, install_dir, config=config,
                        )
                    else:
                        systemd_path, previous_dropin = _write_systemd_dropin(systemd_dir, args.service_name, install_dir)
                if not args.no_systemd:
                    _systemd_reload(args.systemctl)

                state = dict(before_state)
                state.update(
                    {
                        "last_status": "success",
                        "last_result": f"runtime bootstrap updated to {target}",
                        "last_target": target,
                        "last_attempt_ts": int(time.time()),
                        "last_session_id": "runtime-bootstrap",
                    }
                )
                _state_write(state_path, state)

                service_result: dict[str, Any] = {"skipped": True}
                if not args.no_systemd:
                    service_result = _restart_and_health(args.systemctl, args.service_name, args.health_timeout_sec)
                if companion_active:
                    service_result["companion"] = _restart_and_health(args.systemctl, companion, args.health_timeout_sec)

                post_scheduler = _scheduler_status(install_dir, config)
                post_import = _install_runtime_probe(install_dir, target)
                forbidden_removed = _remove_forbidden_production_tree(forbidden_dir)
                receipt = {
                    "schema": RECEIPT_SCHEMA,
                    "status": "success",
                    "bridge": (
                        "runtime-to-runtime-pinned-rebuild"
                        if same_version_pinned_rebuild
                        else "runtime-only-activation"
                    ),
                    "target": target,
                    "archive": str(archive),
                    "archive_sha256": _sha256(archive),
                    "manifest_sha256": _sha256(runtime_dir / MANIFEST_NAME),
                    "before": {
                        "installed_version": old_runtime_version,
                        "runtime_path": str(old_runtime) if previous_runtime_moved else "",
                        "state_sha256": before_state_sha,
                        "scheduler": before_scheduler,
                        "profile_authority": profile_authority,
                    },
                    "after": {
                        "installed_version": target,
                        "runtime_path": str(runtime_dir),
                        "installed": package_result,
                        "import_probe": post_import,
                        "scheduler": post_scheduler,
                        "state_sha256": _sha256(state_path) if state_path.is_file() else "",
                        "config_includes": config_migration,
                        "declared_profile": declared_profile or None,
                        "forbidden_production_tree_removed": forbidden_removed,
                        "preserved_runtime_cache": preserved_runtime_cache,
                    },
                    "service": {
                        "systemd": not bool(args.no_systemd),
                        "dropin": str(systemd_path) if systemd_path else "",
                        "working_directory": str(install_dir),
                        "kill_mode": "process",
                        "health": service_result,
                    },
                    "scheduler_barrier_created": bool(barrier_created),
                    "rollback_runtime_retained": bool(previous_runtime_moved),
                    "checked_at": datetime.now(timezone.utc).isoformat(),
                }
                receipt_path = _write_receipt(install_dir, receipt)
                receipt["receipt"] = str(receipt_path)
                _write_receipt(install_dir, receipt)
                if activation_journal:
                    _flush_tree(runtime_dir)
                    _flush_installed_packages(Path(package_result["site_dir"]))
                    _flush_console_scripts(install_dir)
                    _write_durable(receipt_path, receipt_path.read_bytes())
                    _write_durable(journal_path, json.dumps({**activation_journal, "phase": "committed"}).encode())
                    _recover_activation_locked(install_dir, systemd_dir, args.service_name)
                elif old_runtime.exists():
                    shutil.rmtree(old_runtime, ignore_errors=True)
                return receipt
            except Exception:
                if durable_recovery and journal_path.exists():
                    recovered = _recover_activation_locked(install_dir, systemd_dir, args.service_name)
                    if recovered["status"] == "rolled_back" and not args.no_systemd:
                        _systemd_reload(args.systemctl)
                        _restart_and_health(args.systemctl, args.service_name, args.health_timeout_sec)
                        if companion_active:
                            _restart_and_health(args.systemctl, companion, args.health_timeout_sec)
                    raise
                if runtime_switched and runtime_dir.exists():
                    shutil.rmtree(runtime_dir)
                if previous_runtime_moved and old_runtime.exists():
                    os.replace(old_runtime, runtime_dir)
                if systemd_path is not None:
                    _restore_dropin(systemd_path, previous_dropin)
                    if not args.no_systemd:
                        _systemd_reload(args.systemctl)
                if package_snapshot is not None:
                    try:
                        _restore_installed_runtime_package(install_dir, package_snapshot)
                    except Exception:
                        pass
                if config.read_bytes() != config_before_bytes:
                    temporary_config = config.with_name(f".{config.name}.rollback-{os.getpid()}.tmp")
                    temporary_config.write_bytes(config_before_bytes)
                    os.chmod(temporary_config, config.stat().st_mode & 0o777)
                    os.replace(temporary_config, config)
                if before_state_bytes is None:
                    state_path.unlink(missing_ok=True)
                else:
                    temporary = state_path.with_name(f".{state_path.name}.rollback-{os.getpid()}.tmp")
                    temporary.write_bytes(before_state_bytes)
                    os.replace(temporary, state_path)
                raise
            finally:
                if not journal_path.exists():
                    if stage.exists():
                        shutil.rmtree(stage, ignore_errors=True)
                    if package_snapshot is not None and package_snapshot.exists():
                        shutil.rmtree(package_snapshot, ignore_errors=True)


def _install_runtime_probe(
    install_dir: Path,
    target: str,
    *,
    expected_cleanup_sha256: str = "",
) -> dict[str, str]:
    python = _venv_python(install_dir)
    cleanup_probe = ""
    if expected_cleanup_sha256:
        cleanup_probe = (
            "import hashlib, pathlib; "
            "import mcd_agent.empty_leads_cleanup as cleanup; "
            "cleanup_path=pathlib.Path(cleanup.__file__).resolve(); "
            "print(str(cleanup_path)); "
            "print(hashlib.sha256(cleanup_path.read_bytes()).hexdigest()); "
        )
    probe = _run(
        [
            str(python),
            "-c",
            "import importlib.metadata as m, pathlib, mcd_agent; "
            "print(m.version('mcd-agent')); print(mcd_agent.__version__); print(mcd_agent.__file__); "
            + cleanup_probe,
        ],
        cwd=install_dir,
    )
    lines = [line.strip() for line in (probe.stdout or "").splitlines() if line.strip()]
    required_lines = 5 if expected_cleanup_sha256 else 3
    if len(lines) < required_lines:
        raise BridgeError(f"post-switch runtime probe mismatch target={target}: {lines!r}")
    if lines[-required_lines] != target or lines[-required_lines + 1] != target:
        raise BridgeError(
            f"installed runtime version mismatch expected={target} "
            f"metadata={lines[-required_lines]} imported={lines[-required_lines + 1]}"
        )
    result = {
        "metadata_version": lines[-required_lines],
        "imported_version": lines[-required_lines + 1],
        "imported_path": str(Path(lines[-required_lines + 2]).resolve()),
    }
    if expected_cleanup_sha256:
        cleanup_path = Path(lines[-2]).resolve()
        cleanup_sha = lines[-1].lower()
        expected_path = (_site_dir(python) / "mcd_agent" / "empty_leads_cleanup.py").resolve()
        if cleanup_path != expected_path:
            raise BridgeError(
                f"installed cleanup module path mismatch expected={expected_path} imported={cleanup_path}"
            )
        if cleanup_sha != expected_cleanup_sha256.lower():
            raise BridgeError(
                f"installed cleanup module hash mismatch expected={expected_cleanup_sha256} actual={cleanup_sha}"
            )
        result["cleanup_module_path"] = str(cleanup_path)
        result["cleanup_module_sha256"] = cleanup_sha
    return result


def initialize_runtime(args: argparse.Namespace) -> dict[str, Any]:
    """Install the verified runtime into a new managed root before OS activation."""
    install = Path(args.install_dir).absolute()
    if install != install.resolve() or install.exists():
        raise BridgeError("initial install requires a new managed runtime directory")
    if not all((args.expected_target, args.expected_archive_sha256, args.expected_manifest_sha256)):
        raise BridgeError("initial install requires exact target, archive and manifest pins")
    config = Path(args.initialize_from_config)
    if config.is_symlink() or not config.is_file():
        raise BridgeError("initial install requires a regular configuration template")
    initial_config = config.read_bytes()
    archive = Path(args.archive)
    archive_sha = _sha256(archive)
    if archive_sha != args.expected_archive_sha256:
        raise BridgeError("initial runtime archive checksum mismatch")
    with tempfile.TemporaryDirectory(prefix="mcd-initial-runtime-") as temp:
        staged = Path(temp) / "runtime"
        manifest = _extract_archive(archive, staged)
        manifest_sha = _sha256(staged / MANIFEST_NAME)
        if manifest_sha != args.expected_manifest_sha256 or manifest["version"] != args.expected_target:
            raise BridgeError("initial runtime manifest pin mismatch")
        if _runtime_dependency_wheelhouse(staged, manifest) is None:
            raise BridgeError("initial runtime requires a pinned offline wheelhouse")
        _require_runtime_profile_closure(config, manifest)
        if getattr(args, "check_initial", False):
            return {"schema": "mcd-initial-runtime-check-v1", "status": "verified",
                    "target": args.expected_target, "archive_sha256": archive_sha,
                    "manifest_sha256": manifest_sha}
        # mkdir owns the fresh root exclusively. Service activation is an OS provider action.
        install.mkdir(mode=0o755)
        try:
            local = install / "etc" / "mcd.toml"
            local.parent.mkdir(mode=0o750)
            local.touch(mode=0o600, exist_ok=False)
            local.write_bytes(initial_config)
            cache = install / "var" / "custom"
            cache.mkdir(parents=True, mode=0o700)
            _run([sys.executable, "-I", "-m", "venv", str(install / "venv")], cwd=Path("/"))
            installed = _install_runtime(install, staged, manifest, custom_cache_dir=cache)
            shutil.move(str(staged), str(install / "runtime"))
            receipt = {
                "schema": RECEIPT_SCHEMA,
                "status": "success",
                "bridge": "initial-runtime-install",
                "target": args.expected_target,
                "archive_sha256": archive_sha,
                "manifest_sha256": manifest_sha,
                "after": {"installed": installed, "config_sha256": _sha256(local)},
                "checked_at": datetime.now(timezone.utc).isoformat(),
            }
            _write_receipt(install, receipt)
        except Exception:
            shutil.rmtree(install)
            raise
    return receipt


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--install-dir", default="/opt/mcd")
    parser.add_argument("--backup-lease-owner", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--archive", help="Locally transported runtime-only archive")
    parser.add_argument("--config")
    parser.add_argument("--expected-archive-sha256")
    parser.add_argument("--expected-manifest-sha256")
    parser.add_argument("--expected-target")
    parser.add_argument("--service-name", default="mcd")
    parser.add_argument("--companion-service", choices=("mcd-api",), help="Restart the installed API if it was already running")
    parser.add_argument("--systemctl", default="systemctl")
    parser.add_argument("--systemd-dir", default="/etc/systemd/system")
    parser.add_argument("--health-timeout-sec", type=int, default=45)
    parser.add_argument("--no-systemd", action="store_true", help="Only for disposable sandbox proof")
    parser.add_argument("--sandbox", action="store_true", help="Allow the disposable no-backup-probe path")
    parser.add_argument(
        "--capture-profile-authority",
        action="store_true",
        help="Read-only pre-bridge profile-selection capture; does not require an archive",
    )
    parser.add_argument(
        "--allow-same-version-rebuild",
        action="store_true",
        help="DEV only: install a different runtime manifest at the same version; exact target/archive/manifest pins are mandatory",
    )
    parser.add_argument("--custom-cache-dir", type=Path, help="Explicit existing data cache for a selected universal resource")
    parser.add_argument("--initialize-from-config", type=Path, help="Install into a fresh root using this pinned initial config")
    parser.add_argument("--check-initial", action="store_true", help="Validate the pinned initial install without writing the managed root")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--durable-recovery", action="store_true", help="Journal activations for local restart recovery")
    parser.add_argument("--native-apt-activation", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--recover-pending", action="store_true", help="Recover an interrupted activation from its local journal")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.recover_pending:
        try:
            result = recover_pending_activation(Path(args.install_dir).resolve(), Path(args.systemd_dir).resolve(), args.service_name)
            if result["status"] == "rolled_back" and not (args.sandbox and args.no_systemd):
                _systemd_reload(args.systemctl)
        except (OSError, ValueError, BridgeError) as exc:
            print(json.dumps({"status": "failed", "reason": str(exc)}), file=sys.stderr)
            return 1
        print(json.dumps(result, sort_keys=True))
        return 0
    if args.capture_profile_authority:
        install_dir = Path(args.install_dir).resolve()
        config = Path(args.config or (install_dir / "etc" / "mcd.toml")).resolve()
        print(json.dumps(_capture_profile_authority(install_dir, config), ensure_ascii=True, indent=2))
        return 0
    if not args.archive:
        print("--archive is required unless --capture-profile-authority is used", file=sys.stderr)
        return 2
    if args.no_systemd and not args.sandbox:
        print("--no-systemd is restricted to --sandbox", file=sys.stderr)
        return 2
    if args.check_initial and not args.initialize_from_config:
        parser.error("--check-initial requires --initialize-from-config")
    try:
        result = initialize_runtime(args) if args.initialize_from_config else bridge(args)
    except (BackupInProgress, ActivationBusy) as exc:
        reason = "backup_in_progress" if isinstance(exc, BackupInProgress) else "activation_lease_busy"
        print(json.dumps({"schema": RECEIPT_SCHEMA, "status": "deferred", "reason": reason,
                          "message": str(exc)}, sort_keys=True))
        return 1
    except Exception as exc:
        payload = {"schema": RECEIPT_SCHEMA, "status": "failed", "reason": str(exc)}
        print(json.dumps(payload, ensure_ascii=True, indent=2))
        return 1
    print(json.dumps(result, ensure_ascii=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
