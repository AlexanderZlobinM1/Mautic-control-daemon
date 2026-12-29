#!/usr/bin/env python3
"""Stage the Ubuntu first-install and updater DEBs for native dpkg-deb builds."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import shutil
import tarfile


ROOT = Path(__file__).resolve().parents[1]
INSTALLER = ROOT / "packaging" / "initial-host-ubuntu"


def stage(args: argparse.Namespace) -> dict[str, str]:
    spec = importlib.util.spec_from_file_location("mcd_initial_kit", Path(__file__).with_name("build-ubuntu-initial-kit.py"))
    assert spec and spec.loader
    kit = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(kit)
    if args.runtime.is_symlink() or kit.sha256(args.runtime) != args.runtime_sha256:
        raise ValueError("runtime archive pin mismatch")
    with tarfile.open(args.runtime, "r:gz") as runtime:
        entry = runtime.getmember("mcd-runtime-manifest.json")
        if not entry.isfile() or entry.size > 2 * 1024 * 1024:
            raise ValueError("invalid runtime manifest entry")
        handle = runtime.extractfile(entry)
        assert handle is not None
        data = handle.read()
    if hashlib.sha256(data).hexdigest() != args.manifest_sha256:
        raise ValueError("runtime manifest pin mismatch")
    manifest = json.loads(data)
    version = manifest.get("version")
    commit = manifest.get("source_commit")
    core_layout = manifest.get("runtime_layout") == "scheduler-core-v1"
    sandbox_fixture = manifest.get("status") in {"sandbox_compatibility_fixture", "sandbox_core_fixture"}
    if (manifest.get("schema") != "mcd-runtime-package-v1" or manifest.get("dependency_wheelhouse") != "wheelhouse"
            or not isinstance(version, str) or not re.fullmatch(r"[0-9][A-Za-z0-9.+~-]{0,80}", version)
            or not isinstance(commit, str) or not re.fullmatch(r"[a-f0-9]{40}", commit)):
        raise ValueError("initial DEB requires a pinned runtime with an offline wheelhouse")
    if version.startswith("1.8.") and not core_layout:
        raise ValueError("MCD 1.8 requires a scheduler-core runtime package")
    package_version = getattr(args, "package_version", None) or version
    if manifest.get("status") == "sandbox_core_fixture" and package_version == version:
        raise ValueError("a sandbox core runtime requires a distinct .aptqaN package version")
    if package_version != version and (
        not sandbox_fixture
        or not re.fullmatch(re.escape(version) + r"\.aptqa[1-9][0-9]*", package_version)
    ):
        raise ValueError("a separate package version suffix is supported only for local APT QA")

    output = args.output
    updater_version = args.updater_version
    if not re.fullmatch(r"[0-9][A-Za-z0-9.+~-]{0,80}", updater_version):
        raise ValueError("invalid updater DEB version")
    if not sandbox_fixture and "~qa" in updater_version:
        raise ValueError("release runtime requires a released updater version")
    registration_min_version = "0.1.0" if core_layout and not sandbox_fixture else "0.1.0~qa2"
    output.mkdir()
    control = output / "DEBIAN"
    control.mkdir()
    (control / "control").write_text(
        "Package: mcd-initial-host\n"
        f"Version: {package_version}\nArchitecture: {args.architecture}\n"
        "Section: admin\nPriority: optional\nMaintainer: MCD Operations\n"
        f"Depends: python3-venv, systemd, mcd-registration-nginx-debian (>= {registration_min_version}), "
        f"mcd-runtime-updater (>= {updater_version})\n"
        "X-MCD-Apt-Activation: backup-lease-v1\n"
        f"X-MCD-Runtime-Archive-SHA256: {args.runtime_sha256}\n"
        f"X-MCD-Runtime-Manifest-SHA256: {args.manifest_sha256}\n"
        "Description: MCD first installation and scheduler service\n",
    )
    replacements = {
        "@VERSION@": version, "@UBUNTU@": args.ubuntu_version, "@ARCH@": args.architecture,
        "@ARCHIVE_SHA@": args.runtime_sha256, "@MANIFEST_SHA@": args.manifest_sha256,
    }
    for name in ("preinst", "postinst"):
        script = (INSTALLER / f"deb-{name}.sh").read_text()
        for key, value in replacements.items():
            script = script.replace(key, value)
        target = control / name
        target.write_text(script)
        target.chmod(0o755)

    payload = output / "usr" / "lib" / "mcd-initial-host"
    payload.mkdir(parents=True)
    shutil.copyfile(args.runtime, payload / "runtime.tar.gz")
    shutil.copyfile(INSTALLER / "initial-mcd.toml", payload / "initial-mcd.toml")
    units = output / "usr" / "lib" / "systemd" / "system"
    units.mkdir(parents=True)
    # dpkg unpacks this before the runtime is activated. Keep the compatible
    # base command until the activation transaction selects the new entrypoint.
    (units / "mcd.service").write_bytes(kit.scheduler_unit())
    if core_layout:
        bridge_spec = importlib.util.spec_from_file_location(
            "mcd_initial_bridge", ROOT / "tools" / "mcd_runtime_bootstrap.py",
        )
        assert bridge_spec and bridge_spec.loader
        bridge = importlib.util.module_from_spec(bridge_spec)
        bridge_spec.loader.exec_module(bridge)
        (payload / "scheduler-core.conf").write_text(
            bridge._systemd_dropin_content(Path("/opt/mcd"), Path("/opt/mcd/etc/mcd.toml")), encoding="utf-8",
        )
    stage_updater(args.updater_output, updater_version)
    return {
        "schema": "mcd-initial-ubuntu-deb-v1", "version": package_version, "runtime_version": version,
        "ubuntu_version": args.ubuntu_version, "architecture": args.architecture,
        "source_commit": commit, "runtime_status": str(manifest.get("status", "release")),
        "runtime_sha256": args.runtime_sha256, "manifest_sha256": args.manifest_sha256,
        "package_filename": f"mcd-initial-host_{package_version}_{args.architecture}.deb",
        "updater_version": updater_version,
        "updater_filename": f"mcd-runtime-updater_{updater_version}_all.deb",
    }


def stage_updater(output: Path, version: str) -> None:
    output.mkdir()
    control = output / "DEBIAN"
    control.mkdir()
    (control / "control").write_text(
        "Package: mcd-runtime-updater\n"
        f"Version: {version}\nArchitecture: all\n"
        "Section: admin\nPriority: optional\nMaintainer: MCD Operations\n"
        "Depends: python3, python3 (>= 3.11) | python3-tomli, systemd, unattended-upgrades\n"
        "Description: MCD runtime update and interrupted activation recovery\n",
    )
    postinst = control / "postinst"
    postinst.write_text('#!/bin/sh\nset -eu\nif [ "$1" = configure ]; then\n    systemctl daemon-reload\nfi\n')
    postinst.chmod(0o755)
    scripts = output / "usr" / "lib" / "mcd-runtime-updater"
    scripts.mkdir(parents=True)
    for filename in ("mcd_runtime_bootstrap.py", "mcd_runtime_updater.py", "mcd_runtime_apt.py"):
        target = scripts / filename
        shutil.copyfile(ROOT / "tools" / filename, target)
        target.chmod(0o755)
    (scripts / "runtime-update-api-v1").write_text("runtime-update\n")
    (scripts / "runtime-apt-adoption-v1").write_text("mcd-runtime-apt-adoption-v1\n")
    bin_dir = output / "usr" / "bin"
    bin_dir.mkdir()
    (bin_dir / "mcd-runtime-updater").symlink_to("../lib/mcd-runtime-updater/mcd_runtime_updater.py")
    units = output / "usr" / "lib" / "systemd" / "system"
    units.mkdir(parents=True)
    for filename in ("mcd-updater.service", "mcd-updater.timer", "mcd-updater-recover.service"):
        unit = (INSTALLER / filename).read_bytes().replace(
            b"/usr/bin/python3 -I /opt/mcd/libexec/mcd_runtime_updater.py", b"/usr/bin/mcd-runtime-updater",
        )
        (units / filename).write_bytes(unit)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", required=True, type=Path)
    parser.add_argument("--runtime-sha256", required=True)
    parser.add_argument("--manifest-sha256", required=True)
    parser.add_argument("--ubuntu-version", choices=("22.04", "24.04"), required=True)
    parser.add_argument("--architecture", choices=("amd64", "arm64"), required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--updater-output", type=Path, required=True)
    parser.add_argument("--updater-version", required=True)
    parser.add_argument("--package-version", help="Optional .aptqaN suffix on a local compatibility runtime")
    print(json.dumps(stage(parser.parse_args()), sort_keys=True))


if __name__ == "__main__":
    main()
