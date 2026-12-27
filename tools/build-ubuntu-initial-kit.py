#!/usr/bin/env python3
"""Assemble a pinned Ubuntu initial-install kit from a prebuilt runtime and provider."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
from pathlib import Path
import shutil
import tarfile


ROOT = Path(__file__).resolve().parents[1]
INSTALLER = ROOT / "packaging" / "initial-host-ubuntu"
PYTHON_MINOR = {"22.04": "3.10", "24.04": "3.12"}


def sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def scheduler_unit(*, core_layout: bool = False) -> bytes:
    unit = (ROOT / "systemd" / "mcd-agent.service").read_bytes().replace(
        b"Description=MCD Agent\n", b"Description=MCD local scheduler\n",
    ).replace(
        b"After=network.target\n", b"After=network.target mcd-updater-recover.service\nRequires=mcd-updater-recover.service\n",
    )
    if core_layout:
        unit = unit.replace(
            b"-m mcd_agent run --config", b"-I -m mcd_scheduler_core --provider mautic --config",
        )
    else:
        unit = unit.replace(b"[Service]\n", b"[Service]\nEnvironment=MCD_RUNTIME_ROLE=scheduler\n")
    return unit + b"Alias=mcd-agent.service\n"


def build(args: argparse.Namespace) -> None:
    inputs = {
        "runtime.tar.gz": (args.runtime, args.runtime_sha256),
        "mcd-registration-nginx-debian.deb": (args.provider, args.provider_sha256),
    }
    for path, digest in inputs.values():
        if path.is_symlink() or not path.is_file() or sha256(path) != digest:
            raise ValueError(f"incorrect input checksum: {path.name}")
    with tarfile.open(args.runtime, "r:gz") as runtime:
        manifest_entry = runtime.getmember("mcd-runtime-manifest.json")
        if not manifest_entry.isfile() or manifest_entry.size > 2 * 1024 * 1024:
            raise ValueError("invalid runtime manifest entry")
        with runtime.extractfile(manifest_entry) as manifest_file:
            manifest_bytes = manifest_file.read()
    if hashlib.sha256(manifest_bytes).hexdigest() != args.manifest_sha256:
        raise ValueError("incorrect runtime manifest checksum")
    manifest = json.loads(manifest_bytes)
    if manifest.get("schema") != "mcd-runtime-package-v1" or manifest.get("dependency_wheelhouse") != "wheelhouse":
        raise ValueError("initial kits require a pinned runtime with an offline wheelhouse")
    deployment = {
        "schema": "mcd-initial-ubuntu-deployment-v1",
        "ubuntu_version": args.ubuntu_version,
        "architecture": args.architecture,
        "python_minor": PYTHON_MINOR[args.ubuntu_version],
        "runtime_version": manifest["version"],
        "runtime_status": manifest.get("status", "release"),
        "source_commit": manifest["source_commit"],
    }
    bytes_members = {
        "mcd-runtime-manifest.json": manifest_bytes,
        "deployment.json": (json.dumps(deployment, indent=2, sort_keys=True) + "\n").encode(),
        "mcd.service": scheduler_unit(core_layout=manifest.get("runtime_layout") == "scheduler-core-v1"),
        "mcd-updater.service": (INSTALLER / "mcd-updater.service").read_bytes(),
        "mcd-updater-recover.service": (INSTALLER / "mcd-updater-recover.service").read_bytes(),
        "mcd-updater.timer": (INSTALLER / "mcd-updater.timer").read_bytes(),
        "initial-host-install.sh": (INSTALLER / "initial-host-install.sh").read_bytes(),
        "initial-mcd.toml": (INSTALLER / "initial-mcd.toml").read_bytes(),
        "mcd_runtime_bootstrap.py": (ROOT / "tools" / "mcd_runtime_bootstrap.py").read_bytes(),
        "mcd_runtime_updater.py": (ROOT / "tools" / "mcd_runtime_updater.py").read_bytes(),
    }
    hashes = {name: digest for name, (_, digest) in inputs.items()}
    hashes.update({name: hashlib.sha256(data).hexdigest() for name, data in bytes_members.items()})
    bytes_members["SHA256SUMS"] = "".join(f"{digest}  {name}\n" for name, digest in sorted(hashes.items())).encode()
    with args.output.open("xb") as raw:
        with gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=0) as compressed:
            with tarfile.open(fileobj=compressed, mode="w") as archive:
                for name, data in sorted(bytes_members.items()):
                    member = tarfile.TarInfo(name)
                    member.size = len(data)
                    member.mode = 0o755 if name == "initial-host-install.sh" else 0o644
                    archive.addfile(member, io.BytesIO(data))
                for name, (path, _) in sorted(inputs.items()):
                    member = tarfile.TarInfo(name)
                    member.mode = 0o644
                    member.size = path.stat().st_size
                    with path.open("rb") as handle:
                        archive.addfile(member, handle)
    print(json.dumps({**deployment, "kit_sha256": sha256(args.output), "payload_sha256": hashes}, sort_keys=True))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", required=True, type=Path)
    parser.add_argument("--runtime-sha256", required=True)
    parser.add_argument("--manifest-sha256", required=True)
    parser.add_argument("--provider", required=True, type=Path)
    parser.add_argument("--provider-sha256", required=True)
    parser.add_argument("--ubuntu-version", choices=tuple(PYTHON_MINOR), required=True)
    parser.add_argument("--architecture", choices=("amd64", "arm64"), required=True)
    parser.add_argument("--output", type=Path, required=True)
    build(parser.parse_args())


if __name__ == "__main__":
    main()
