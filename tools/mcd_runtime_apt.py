"""Install one approved revision through the host's signed MCD APT source."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from platform import freedesktop_os_release as _os_release
import re
import shutil
import stat
import subprocess
import tempfile


PACKAGE = "mcd-initial-host"
SOURCE = Path("/etc/apt/sources.list.d/salessnap-mcd.list")
KEYRING = Path("/etc/apt/keyrings/salessnap-mcd.asc")
CACHE = Path("/var/lib/mcd-runtime-updater")
INSTALL_ROOT = Path("/opt/mcd")
VERSION = re.compile(r"1\.(?:8|9|[1-9][0-9]+)\.(?:0|[1-9][0-9]*)")
SHA256 = re.compile(r"[0-9a-f]{64}")
_MUTATION = re.compile(r"^(Inst|Conf|Remv|Purg) (\S+)", re.MULTILINE)


class AptUpdateError(ValueError):
    pass


def _run(*args: str, cwd: Path | None = None, timeout: int = 120) -> str:
    try:
        result = subprocess.run(
            args, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            env={**os.environ, "LC_ALL": "C", "DEBIAN_FRONTEND": "noninteractive", "NEEDRESTART_MODE": "l"},
            timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise AptUpdateError("runtime_apt_command_timeout") from exc
    if result.returncode:
        raise AptUpdateError("runtime_apt_command_failed")
    return result.stdout


def _checked_source() -> tuple[str, str]:
    architecture = _run("/usr/bin/dpkg", "--print-architecture").strip()
    if architecture not in {"amd64", "arm64"}:
        raise AptUpdateError("runtime_apt_architecture_unsupported")
    for path in (SOURCE, KEYRING):
        try:
            attrs = path.lstat()
        except FileNotFoundError as exc:
            raise AptUpdateError("runtime_apt_source_missing") from exc
        if not stat.S_ISREG(attrs.st_mode) or attrs.st_uid != 0 or attrs.st_mode & 0o022:
            raise AptUpdateError("runtime_apt_source_invalid")
    prefix = f"deb [arch={architecture} signed-by={KEYRING}] https://repo.sales-snap.com/mcd/ubuntu"
    match = re.fullmatch(re.escape(prefix) + r"/? (jammy|noble) main", SOURCE.read_text().strip())
    if not match:
        raise AptUpdateError("runtime_apt_source_invalid")
    system = _os_release()
    if system.get("ID") != "ubuntu" or system.get("VERSION_CODENAME") != match[1]:
        raise AptUpdateError("runtime_apt_suite_mismatch")
    return architecture, match[1]


def _options(stage: Path) -> list[str]:
    return [
        "-o", f"Dir::Etc::sourcelist={SOURCE}", "-o", "Dir::Etc::sourceparts=-",
        "-o", f"Dir::State::lists={stage / 'lists'}", "-o", f"Dir::Cache::archives={stage / 'archives'}",
        "-o", "Acquire::AllowInsecureRepositories=false",
        "-o", "Acquire::AllowDowngradeToInsecureRepositories=false",
        "-o", "APT::Get::AllowUnauthenticated=false", "-o", "APT::Update::Error-Mode=any",
        "-o", "APT::Get::AutomaticRemove=false",
    ]


def _package_status() -> tuple[str, str]:
    result = _run("/usr/bin/dpkg-query", "-W", "-f=${db:Status-Status} ${Version}", PACKAGE).split()
    if len(result) != 2 or not VERSION.fullmatch(result[1]):
        raise AptUpdateError("runtime_apt_installed_package_invalid")
    return result[0], result[1]


def _download(stage: Path, architecture: str, suite: str, version: str) -> dict:
    filename = f"{PACKAGE}_{version}_{architecture}.deb"
    records = _run("/usr/bin/apt-cache", *_options(stage), "show", f"{PACKAGE}={version}")
    matches = []
    for stanza in records.split("\n\n"):
        fields = dict(line.split(": ", 1) for line in stanza.splitlines()
                      if line and not line.startswith(" ") and ": " in line)
        if (fields.get("Package"), fields.get("Version"), fields.get("Architecture"), fields.get("Filename")) == (
            PACKAGE, version, architecture, f"pool/mcd/{suite}/{filename}",
        ):
            matches.append(fields)
    if len(matches) != 1 or not SHA256.fullmatch(matches[0].get("SHA256", "")):
        raise AptUpdateError("runtime_apt_exact_package_unavailable")
    _run("/usr/bin/apt-get", *_options(stage), "download", f"{PACKAGE}={version}", cwd=stage, timeout=300)
    pin = {"version": version, "filename": filename, "sha256": matches[0]["SHA256"]}
    artifact = _verify(stage, pin, architecture)
    if str(artifact.stat().st_size) != matches[0].get("Size"):
        raise AptUpdateError("runtime_apt_package_size_mismatch")
    return pin


def _verify(stage: Path, pin: dict, architecture: str) -> Path:
    version, digest = pin["version"], pin["sha256"]
    if not VERSION.fullmatch(version) or not SHA256.fullmatch(digest):
        raise AptUpdateError("runtime_apt_package_pin_invalid")
    filename = f"{PACKAGE}_{version}_{architecture}.deb"
    path = stage / filename
    if pin["filename"] != filename or path.is_symlink() or not path.is_file():
        raise AptUpdateError("runtime_apt_package_pin_invalid")
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            hasher.update(chunk)
    if hasher.hexdigest() != digest:
        raise AptUpdateError("runtime_apt_package_digest_mismatch")
    identity = _run("/usr/bin/dpkg-deb", "-f", str(path), "Package", "Version", "Architecture").splitlines()
    if identity != [f"Package: {PACKAGE}", f"Version: {version}", f"Architecture: {architecture}"]:
        raise AptUpdateError("runtime_apt_package_identity_mismatch")
    return path


def _install_plan(stage: Path, path: Path, architecture: str, *, rollback: bool = False) -> list[str]:
    # Give APT only the previously authenticated local DEB and the installed
    # package database. Empty source lists and caches leave no remote package
    # candidates even if system dependencies change after the simulation.
    offline = stage / "offline"
    offline.mkdir(mode=0o755, exist_ok=True)
    for name in ("sources", "lists", "archives"):
        (offline / name).mkdir(mode=0o755, exist_ok=True)
    options = [
        "-o", "Dir::Etc::sourcelist=/dev/null", "-o", f"Dir::Etc::sourceparts={offline / 'sources'}",
        "-o", f"Dir::State::lists={offline / 'lists'}", "-o", f"Dir::Cache::archives={offline / 'archives'}",
        "-o", "Dir::Cache::pkgcache=", "-o", "Dir::Cache::srcpkgcache=",
        "-o", "APT::Get::AutomaticRemove=false",
        "--no-install-recommends", "--no-install-suggests", "--no-remove",
    ]
    if rollback:
        options.append("--allow-downgrades")
    simulated = _run("/usr/bin/apt-get", *options, "-s", "install", str(path))
    actions = _MUTATION.findall(simulated)
    if (not actions or any(action not in {"Inst", "Conf"} or name not in {PACKAGE, f"{PACKAGE}:{architecture}"}
                           for action, name in actions)
            or sum(action == "Inst" for action, _ in actions) > 1):
        raise AptUpdateError("runtime_apt_would_change_other_packages")
    return ["/usr/bin/apt-get", *options, "-y", "install", str(path)]


def _runtime_version(install_dir: Path, bridge) -> str:
    return json.loads((install_dir / "runtime" / bridge.MANIFEST_NAME).read_text())["version"]


def _journal(install_dir: Path) -> Path:
    return install_dir / "var" / "updates" / "apt-package-activation.json"


def _clear(install_dir: Path, bridge, stage: Path) -> None:
    journal = _journal(install_dir)
    journal.unlink()
    bridge._flush_directory(journal.parent)
    shutil.rmtree(stage)


def _recover(install_dir: Path, bridge, config: Path, journal: dict) -> dict:
    stage = CACHE / journal["stage"]
    if (stage.parent != CACHE or not re.fullmatch(r"transaction-[a-zA-Z0-9_]+", stage.name) or stage.is_symlink()
            or journal.get("schema") != "mcd-apt-package-activation-v1"):
        raise AptUpdateError("runtime_apt_journal_invalid")
    architecture = journal["architecture"]
    if architecture != _run("/usr/bin/dpkg", "--print-architecture").strip():
        raise AptUpdateError("runtime_apt_architecture_mismatch")
    previous, target = journal["previous"], journal["target"]
    # Boot recovery and DEB postinst share the bridge's real activation journal.
    # This separate record covers only the dpkg package state.
    bridge.recover_pending_activation(install_dir, Path("/etc/systemd/system"), "mcd")
    active = _runtime_version(install_dir, bridge)
    if active not in {previous["version"], target["version"]}:
        raise AptUpdateError("runtime_apt_recovery_runtime_mismatch")
    status, package_version = _package_status()
    if package_version not in {previous["version"], target["version"]}:
        raise AptUpdateError("runtime_apt_recovery_package_mismatch")
    if (status, package_version) != ("installed", active):
        pin = previous if active == previous["version"] else target
        path = _verify(stage, pin, architecture)
        with bridge._backup_activation_guard(install_dir, config):
            pass
        plan = _install_plan(stage, path, architecture, rollback=active == previous["version"])
        _run(*plan, timeout=900)
    if _package_status() != ("installed", active) or _runtime_version(install_dir, bridge) != active:
        raise AptUpdateError("runtime_apt_recovery_unconfirmed")
    _clear(install_dir, bridge, stage)
    return {
        "status": "updated" if active == target["version"] else "rolled_back",
        "version": active, "sha256": target["sha256"] if active == target["version"] else previous["sha256"],
    }


def recover(install_dir: Path, bridge, config: Path) -> dict | None:
    journal = _journal(install_dir)
    if not journal.is_file():
        return None
    if install_dir != INSTALL_ROOT:
        raise AptUpdateError("runtime_apt_install_root_invalid")
    with bridge._exclusive_lock(install_dir / "var" / "mcd-apt-updater.lock"):
        if not journal.is_file():
            return None
        return _recover(install_dir, bridge, config, json.loads(journal.read_text()))


def apply(install_dir: Path, bridge, config: Path, current: str, target: str, admitted) -> dict:
    if install_dir != INSTALL_ROOT:
        raise AptUpdateError("runtime_apt_install_root_invalid")
    with bridge._exclusive_lock(install_dir / "var" / "mcd-apt-updater.lock"):
        journal = _journal(install_dir)
        if journal.exists():
            return _recover(install_dir, bridge, config, json.loads(journal.read_text()))
        if (_package_status() != ("installed", current) or _runtime_version(install_dir, bridge) != current
                or _run("/usr/bin/dpkg", "--audit").strip()):
            raise AptUpdateError("runtime_apt_local_package_state_invalid")
        with bridge._backup_activation_guard(install_dir, config):
            pass
        architecture, suite = _checked_source()
        CACHE.mkdir(mode=0o755, parents=True, exist_ok=True)
        stage = Path(tempfile.mkdtemp(prefix="transaction-", dir=CACHE))
        stage.chmod(0o755)
        try:
            (stage / "lists").mkdir()
            (stage / "archives").mkdir()
            _run("/usr/bin/apt-get", *_options(stage), "update", timeout=300)
            previous = _download(stage, architecture, suite, current)
            candidate = _download(stage, architecture, suite, target)
            if (_package_status() != ("installed", current) or _runtime_version(install_dir, bridge) != current
                    or _run("/usr/bin/dpkg", "--audit").strip()):
                raise AptUpdateError("runtime_apt_local_package_state_invalid")
            if not admitted():
                raise AptUpdateError("runtime_apt_admission_changed")
            with bridge._backup_activation_guard(install_dir, config):
                pass
            data = {
                "schema": "mcd-apt-package-activation-v1", "stage": stage.name, "architecture": architecture,
                "previous": previous, "target": candidate,
            }
            path = _verify(stage, candidate, architecture)
            plan = _install_plan(stage, path, architecture)
            bridge._flush_tree(stage)
            journal.parent.mkdir(parents=True, exist_ok=True)
            bridge._write_durable(journal, json.dumps(data, sort_keys=True).encode())
            try:
                _run(*plan, timeout=900)
            except AptUpdateError:
                return _recover(install_dir, bridge, config, data)
            if (_package_status() != ("installed", target)
                    or _runtime_version(install_dir, bridge) != target):
                return _recover(install_dir, bridge, config, data)
            _clear(install_dir, bridge, stage)
            return {"status": "updated", "version": target, "sha256": candidate["sha256"]}
        finally:
            if stage.is_dir() and not journal.exists():
                shutil.rmtree(stage)
