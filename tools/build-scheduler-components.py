#!/usr/bin/env python3
"""Build separate, source-pinned MCD scheduler component candidates."""

from __future__ import annotations

import argparse
import ast
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
from zipfile import ZipFile


COMPONENTS = {
    "scheduler-core": "mcd_scheduler_core",
    "mautic-queue-provider": "mcd_mautic_queue_provider",
    "backup-provider": "mcd_backup_provider",
}


def git(source: Path, *args: str) -> bytes:
    return subprocess.check_output(["git", "-C", str(source), *args])


def audit_core_imports(wheel: ZipFile, names: list[str], module: str) -> dict[str, object]:
    imports: set[str] = set()
    modules = [name for name in names if name.startswith(module + "/") and name.endswith(".py")]
    for name in modules:
        tree = ast.parse(wheel.read(name), filename=name)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.update(alias.name.split(".", 1)[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                imports.add(node.module.split(".", 1)[0])
    outside_core = imports - sys.stdlib_module_names - {module}
    if outside_core:
        raise ValueError(f"standalone scheduler wheel imports external packages: {sorted(outside_core)}")
    return {"audited_modules": sorted(modules), "external_imports": []}


def build(source: Path, output: Path, component: str, commit: str, epoch: str) -> dict[str, object]:
    module = COMPONENTS[component]
    project = f"packaging/{component}/pyproject.toml"
    raw = git(source, "archive", "--format=tar", commit, module, project)
    with TemporaryDirectory(prefix="mcd-scheduler-component-") as temp:
        stage = Path(temp)
        with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
            for entry in archive:
                path = PurePosixPath(entry.name)
                if entry.isdir():
                    continue
                if not entry.isfile() or path.is_absolute() or ".." in path.parts:
                    raise ValueError(f"unsafe source member: {entry.name}")
                destination = stage / ("pyproject.toml" if entry.name == project else entry.name)
                destination.parent.mkdir(parents=True, exist_ok=True)
                stream = archive.extractfile(entry)
                if stream is None:
                    raise ValueError(f"source member unreadable: {entry.name}")
                destination.write_bytes(stream.read())
        wheel_dir = stage / "output"
        subprocess.run(
            [sys.executable, "-m", "pip", "wheel", "--no-index", "--no-deps", "--no-build-isolation",
             "--disable-pip-version-check", "--wheel-dir", str(wheel_dir), str(stage)],
            check=True, stdout=sys.stderr,
            env={**os.environ, "SOURCE_DATE_EPOCH": epoch},
        )
        wheel, = wheel_dir.glob("*.whl")
        with ZipFile(wheel) as zipped:
            members = zipped.namelist()
            boundary = audit_core_imports(zipped, members, module) if component == "scheduler-core" else None
        if not any(member.startswith(module + "/") for member in members):
            raise ValueError(f"module missing in {wheel.name}")
        if any(not (name.split("/")[0] == module or name.split("/")[0].endswith(".dist-info"))
               for name in members):
            raise ValueError(f"unexpected wheel payload in {wheel.name}")
        data = wheel.read_bytes()
        destination = output / wheel.name
        # Refuse to replace an already named artifact, even for a QA build.
        with destination.open("xb") as handle:
            handle.write(data)
        return {
            "component": component,
            "wheel": wheel.name,
            "wheel_sha256": hashlib.sha256(data).hexdigest(),
            "wheel_size": len(data),
            "members": sorted(members),
            **({"package_boundary": boundary} if boundary is not None else {}),
        }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--commit", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    commit = git(args.source, "rev-parse", "--verify", "HEAD^{commit}").decode().strip()
    if commit != args.commit:
        parser.error("--commit must be the exact full HEAD revision")
    epoch = git(args.source, "show", "-s", "--format=%ct", commit).decode().strip()
    args.output.mkdir(parents=True, exist_ok=False)
    built = [build(args.source, args.output, component, commit, epoch) for component in COMPONENTS]
    receipt = {
        "schema": "mcd-scheduler-component-build-v1",
        "status": "qa_candidate",
        "source_commit": commit,
        "components": built,
    }
    with (args.output / "component-build.json").open("x", encoding="utf-8") as handle:
        json.dump(receipt, handle, indent=2, sort_keys=True)
        handle.write(chr(10))
    print(json.dumps(receipt, sort_keys=True))


if __name__ == "__main__":
    main()
