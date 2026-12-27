#!/usr/bin/env python3
"""Build the detached, runtime-only MCD self-update archive.

The source checkout remains the input to the release gate, but it must never
become the production runtime payload.  The resulting archive contains only
the importable agent package, runtime resources, dependency requirements, a
wheel built from the exact source, and a manifest whose payload hashes do not
include the manifest itself.  The archive hash and source archive hash belong
to the external release receipt, so the manifest is not self-referential.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from datetime import datetime, timezone


MANIFEST_NAME = "mcd-runtime-manifest.json"
MANIFEST_SCHEMA = "mcd-runtime-package-v1"
SCHEDULER_CORE_LAYOUT = "scheduler-core-v1"
CORE_CANONICAL_SPEC = {
    "local_ref": "origin/release/mcd-1.8",
    "remote_ref": "refs/heads/release/mcd-1.8",
}
DEV_CANONICAL_REF = "origin/codex/mcd-1.7.17-plugin-config"
DEV_REMOTE_REF = "refs/heads/codex/mcd-1.7.17-plugin-config"
LANE_SPECS = {
    "stable": {"local_ref": "origin/main", "remote_ref": "refs/heads/main"},
    "dev": {"local_ref": DEV_CANONICAL_REF, "remote_ref": DEV_REMOTE_REF},
}
REQUIRED_RUNTIME_FILES = {
    "mcd_agent/__init__.py",
    "mcd_agent/daemon.py",
    "mcd_agent/empty_leads_cleanup.py",
    "mcd_agent/state_push.py",
    "mcd_agent/mcd_control.py",
}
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


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _source_version(source: Path) -> str:
    init = source / "mcd_agent" / "__init__.py"
    text = init.read_text(encoding="utf-8")
    marker = '__version__ = "'
    start = text.find(marker)
    if start < 0:
        raise RuntimeError(f"cannot find __version__ in {init}")
    start += len(marker)
    end = text.find('"', start)
    if end <= start:
        raise RuntimeError(f"cannot parse __version__ in {init}")
    return text[start:end]


def _git_commit(source: Path, ref: str) -> str:
    proc = subprocess.run(
        ["git", "rev-parse", "--verify", f"{ref}^{{commit}}"],
        cwd=str(source),
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "git revision lookup failed").strip()
        raise RuntimeError(f"cannot resolve canonical source commit {ref}: {detail}")
    commit = (proc.stdout or "").strip()
    if not re.fullmatch(r"[0-9a-fA-F]{40}", commit):
        raise RuntimeError(f"git revision lookup returned invalid commit for {ref}: {commit!r}")
    return commit.lower()


def _remote_branch_commit(source: Path, remote_ref: str) -> str:
    proc = subprocess.run(
        ["git", "ls-remote", "origin", remote_ref],
        cwd=str(source),
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "remote ref lookup failed").strip()
        raise RuntimeError(f"cannot read canonical remote ref {remote_ref}: {detail}")
    rows = [line.split() for line in (proc.stdout or "").splitlines() if line.strip()]
    if len(rows) != 1 or len(rows[0]) != 2 or rows[0][1] != remote_ref:
        raise RuntimeError(
            f"canonical remote ref readback is missing or ambiguous: {remote_ref}"
        )
    commit = rows[0][0].lower()
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise RuntimeError(f"canonical remote ref returned invalid commit: {commit!r}")
    return commit


def _dev_lane_spec(canonical_ref: str | None) -> dict[str, str]:
    if not canonical_ref:
        return LANE_SPECS["dev"]
    ref = str(canonical_ref).strip()
    if ref.startswith("refs/heads/"):
        branch = ref.removeprefix("refs/heads/")
    else:
        branch = ref
        ref = f"refs/heads/{branch}"
    if not re.fullmatch(r"codex/mcd-[A-Za-z0-9][A-Za-z0-9._/-]*", branch):
        raise RuntimeError(
            "Dev canonical ref must be a named codex/mcd-* branch"
        )
    return {
        "local_ref": f"origin/{branch}",
        "remote_ref": ref,
    }


def _canonical_source_commit(
    source: Path,
    requested: str,
    lane: str = "stable",
    canonical_ref: str | None = None,
    *, core_layout: bool = False,
) -> tuple[str, dict[str, str]]:
    if lane not in LANE_SPECS:
        raise RuntimeError(f"unsupported release lane: {lane}")
    if canonical_ref and lane != "dev":
        raise RuntimeError("canonical ref override is supported only for the Dev lane")
    if core_layout and lane != "stable":
        raise RuntimeError("scheduler-core release packaging uses the canonical stable source")
    spec = CORE_CANONICAL_SPEC if core_layout else LANE_SPECS[lane]
    if lane == "dev":
        spec = _dev_lane_spec(canonical_ref)
    head = _git_commit(source, "HEAD")
    canonical = _git_commit(source, spec["local_ref"])
    if head != canonical:
        if lane == "stable":
            raise RuntimeError(f"source checkout is not canonical {spec['local_ref']}: HEAD={head} {spec['local_ref']}={canonical}")
        raise RuntimeError(
            f"source checkout is not canonical Dev ref: HEAD={head} {spec['local_ref']}={canonical}"
        )
    remote = _remote_branch_commit(source, spec["remote_ref"])
    if remote != canonical:
        raise RuntimeError(
            f"canonical {lane} remote readback mismatch: {spec['remote_ref']}={remote} local={canonical}"
        )
    requested = str(requested or "").strip().lower()
    if requested and requested != canonical:
        raise RuntimeError(
            f"source commit mismatch: requested={requested} canonical_{lane}={canonical}"
        )
    version = _source_version(source)
    if not core_layout and re.match(r"^1\.8(?:\.|$)", version):
        raise RuntimeError("MCD 1.8 requires a scheduler-core package and separately pinned providers")
    if core_layout and (
        not re.fullmatch(r"1\.8\.\d+", version)
        or version != _project_version(source / "packaging" / "core-runtime" / "pyproject.toml")
    ):
        raise RuntimeError("MCD 1.8 source and scheduler-core versions must match")
    if lane == "dev" and not re.fullmatch(r"1\.7\.\d+", version):
        raise RuntimeError(f"Dev canonical lane requires a 1.7.x source version, got {version}")
    return canonical, {"local_ref": spec["local_ref"], "remote_ref": spec["remote_ref"]}


def _copy_runtime_resources(source: Path, stage: Path) -> None:
    package = source / "mcd_agent"
    requirements = source / "requirements.txt"
    if not package.is_dir():
        raise RuntimeError(f"runtime package is missing: {package}")
    if not requirements.is_file():
        raise RuntimeError(f"runtime requirements are missing: {requirements}")

    shutil.copytree(package, stage / "mcd_agent", symlinks=True, ignore=_ignore_runtime_artifacts)
    shutil.copy2(requirements, stage / "requirements.txt")
    missing = sorted(
        relative
        for relative in REQUIRED_RUNTIME_FILES
        if not (stage / relative).is_file()
    )
    if missing:
        raise RuntimeError(f"runtime package is missing required import files: {missing}")

    etc_src = source / "etc"
    if etc_src.is_dir():
        etc_dst = stage / "etc"
        etc_dst.mkdir()
        for item in sorted(etc_src.iterdir()):
            if item.is_file() and item.name.startswith("mcd-agent") and item.suffix == ".toml":
                shutil.copy2(item, etc_dst / item.name)


def _ignore_runtime_artifacts(_path: str, names: list[str]) -> set[str]:
    return {
        name
        for name in names
        if name in {"__pycache__", ".pytest_cache", ".mypy_cache"}
        or name.endswith(".pyc")
        or name.startswith("._")
        or name == ".DS_Store"
    }


def _build_wheel(source: Path, wheel_dir: Path) -> Path:
    wheel_dir.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    # Setuptools may otherwise retain deleted modules in source/build/lib.
    # Build from the exact tracked Git snapshot, never a reused build tree.
    archived = subprocess.run(["git", "archive", "--format=tar", "HEAD"], cwd=source,
                              capture_output=True, check=False)
    if archived.returncode != 0:
        raise RuntimeError("runtime wheel source snapshot unavailable")
    with tempfile.TemporaryDirectory(prefix="mcd-wheel-source-") as temporary:
        snapshot = Path(temporary)
        with tarfile.open(fileobj=io.BytesIO(archived.stdout), mode="r:") as archive:
            for member in archive.getmembers():
                relative = Path(member.name)
                if relative.is_absolute() or ".." in relative.parts or not (member.isdir() or member.isfile()):
                    raise RuntimeError("runtime wheel source snapshot contains unsupported paths")
                target = snapshot / relative
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(archive.extractfile(member).read())
                    target.chmod(member.mode & 0o777)
        proc = subprocess.run(
            [sys.executable, "-m", "pip", "wheel", "--disable-pip-version-check",
             "--no-input", "--no-deps", "--no-build-isolation", "--wheel-dir",
             str(wheel_dir.resolve()), str(snapshot)],
            cwd=snapshot, env=env, capture_output=True, text=True,
        )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "pip wheel failed").strip()
        raise RuntimeError(f"runtime wheel build failed: {detail}")
    wheels = sorted(wheel_dir.glob("*.whl"))
    if len(wheels) != 1:
        raise RuntimeError(f"runtime wheel build produced {len(wheels)} wheels")
    return wheels[0]


def _project_version(project: Path) -> str:
    match = re.search(r'^version = "([0-9][A-Za-z0-9.+]*)"$', project.read_text(), re.MULTILINE)
    if not match:
        raise RuntimeError(f"runtime component version is missing: {project}")
    return match.group(1)


def _build_core_layout(source: Path, stage: Path, work: Path, commit: str) -> tuple[Path, dict[str, dict[str, str]]]:
    import importlib.util
    import zipfile

    projects = {
        "mcd-agent": ("core-runtime", "mcd_scheduler_core"),
        "mcd-runtime-provider": ("runtime-provider", "mcd_agent"),
        "mcd-mautic-queue-provider": ("mautic-queue-provider", "mcd_mautic_queue_provider"),
        "mcd-backup-provider": ("backup-provider", "mcd_backup_provider"),
    }
    roots = [module for _, module in projects.values()]
    manifests = [f"packaging/{project}/pyproject.toml" for project, _ in projects.values()]
    blob = subprocess.check_output(
        ["git", "-C", str(source), "archive", "--format=tar", commit,
         *roots, *manifests, "sitecustomize.py", "requirements.txt", "etc"],
    )
    snapshot = work / "tracked"
    snapshot.mkdir()
    with tarfile.open(fileobj=io.BytesIO(blob)) as archive:
        for entry in archive:
            path = PurePosixPath(entry.name)
            if entry.isdir():
                continue
            if not entry.isfile() or path.is_absolute() or ".." in path.parts:
                raise RuntimeError("invalid scheduler component source member")
            output = snapshot / path
            output.parent.mkdir(exist_ok=True, parents=True)
            file = archive.extractfile(entry)
            if file is None:
                raise RuntimeError("unreadable scheduler component source member")
            output.write_bytes(file.read())
    core_version = _project_version(snapshot / manifests[0])
    source_init = snapshot / "mcd_agent" / "__init__.py"
    init = re.sub(r'^__version__ = "[^"]+"$', f'__version__ = "{core_version}"',
                  source_init.read_text(), flags=re.MULTILINE)
    source_init.write_text(init, encoding="utf-8")
    _copy_runtime_resources(snapshot, stage)
    shutil.copytree(snapshot / "mcd_scheduler_core", stage / "mcd_scheduler_core")

    audit_spec = importlib.util.spec_from_file_location(
        "mcd_build_component_audit", source / "tools" / "build-scheduler-components.py",
    )
    if audit_spec is None or audit_spec.loader is None:
        raise RuntimeError("core wheel audit is unavailable")
    audit = importlib.util.module_from_spec(audit_spec)
    audit_spec.loader.exec_module(audit)
    epoch = subprocess.check_output(["git", "-C", str(source), "show", "-s", "--format=%ct", commit], text=True).strip()
    wheels: dict[str, Path] = {}
    components: dict[str, dict[str, str]] = {}
    for distribution, (project, module) in projects.items():
        root = work / project
        root.mkdir()
        shutil.copytree(snapshot / module, root / module)
        project_file = snapshot / "packaging" / project / "pyproject.toml"
        metadata = project_file.read_text()
        if distribution == "mcd-runtime-provider":
            shutil.copyfile(snapshot / "sitecustomize.py", root / "sitecustomize.py")
        if distribution in {"mcd-mautic-queue-provider", "mcd-backup-provider"}:
            metadata = re.sub(r'"mcd-scheduler-core[^\"]*"',
                              '"mcd-agent>=1.8,<1.9", "mcd-runtime-provider>=1,<2"', metadata)
        (root / "pyproject.toml").write_text(metadata, encoding="utf-8")
        destination = stage / ("wheel" if distribution == "mcd-agent" else "components")
        destination.mkdir(exist_ok=True)
        version = _project_version(project_file)
        expected = destination / f"{distribution.replace('-', '_')}-{version}-py3-none-any.whl"
        subprocess.run(
            [sys.executable, "-m", "pip", "wheel", "--no-index", "--no-deps", "--no-build-isolation",
             "--disable-pip-version-check", "--wheel-dir", str(destination), str(root)],
            check=True, stdout=sys.stderr, env={**os.environ, "SOURCE_DATE_EPOCH": epoch},
        )
        if not expected.is_file():
            raise RuntimeError(f"scheduler component wheel was not built: {expected.name}")
        wheels[distribution] = expected
        if distribution == "mcd-agent":
            with zipfile.ZipFile(expected) as package:
                names = package.namelist()
                if any(not name.startswith((module + "/", f"mcd_agent-{version}.dist-info/")) for name in names):
                    raise RuntimeError("main MCD wheel contains files outside the core")
                audit.audit_core_imports(package, names, module)
        else:
            components[distribution] = {"wheel": expected.relative_to(stage).as_posix(), "version": version}
    return wheels["mcd-agent"], components


def _dependency_wheel_inputs(directory: Path | None) -> list[Path]:
    if directory is None:
        return []
    if directory.is_symlink() or not directory.is_dir():
        raise RuntimeError("dependency wheelhouse input must be a regular directory")
    paths = sorted(directory.iterdir())
    if not paths:
        raise RuntimeError("dependency wheelhouse input is empty")
    for path in paths:
        if (path.is_symlink() or not path.is_file() or path.suffix != ".whl"
                or re.fullmatch(r"[A-Za-z0-9_.+-]+\.whl", path.name) is None):
            raise RuntimeError("dependency wheelhouse input contains a non-wheel")
    return paths


def _copy_dependency_wheelhouse(stage: Path, inputs: list[Path]) -> dict[str, str]:
    if not inputs:
        return {}
    destination = stage / "wheelhouse"
    if destination.exists() or destination.is_symlink():
        raise RuntimeError("dependency wheelhouse collides with runtime payload")
    destination.mkdir()
    for path in inputs:
        shutil.copy2(path, destination / path.name)
    # Standard pip requirements options also protect an older updater whose
    # code does not know the optional manifest field. The path is relative to
    # this verified requirements file, not to the caller's working directory.
    requirements = stage / "requirements.txt"
    original = requirements.read_text(encoding="utf-8")
    requirements.write_text("--no-index\n--find-links ./wheelhouse\n--only-binary=:all:\n" + original, encoding="utf-8")
    return {"dependency_wheelhouse": "wheelhouse"}


def _normalise_tarinfo(info: tarfile.TarInfo) -> tarfile.TarInfo:
    info.uid = 0
    info.gid = 0
    info.uname = ""
    info.gname = ""
    info.mtime = 0
    return info


def _write_deterministic_archive(stage: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("wb") as raw:
        import gzip

        with gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as compressed:
            with tarfile.open(fileobj=compressed, mode="w") as archive:
                for path in sorted(stage.rglob("*")):
                    archive.add(
                        path,
                        arcname=path.relative_to(stage).as_posix(),
                        recursive=False,
                        filter=_normalise_tarinfo,
                    )


def build(source: Path, destination: Path, *, source_commit: str = "", source_archive_sha256: str = "",
          universal_workload_ref: Path | None = None, universal_workload_archive: Path | None = None,
          dependency_wheelhouse: Path | None = None, lane: str = "stable",
          canonical_ref: str | None = None, core_layout: bool = False, sandbox: bool = False) -> Path:
    source = source.resolve()
    if sandbox:
        if not core_layout or canonical_ref or source_commit != _git_commit(source, "HEAD"):
            raise RuntimeError("local scheduler QA requires --scheduler-core and the exact source commit")
        lane_metadata = {"local_ref": "HEAD", "remote_ref": ""}
    else:
        source_commit, lane_metadata = _canonical_source_commit(
            source, source_commit, lane, canonical_ref, core_layout=core_layout,
        )
    version = _project_version(source / "packaging" / "core-runtime" / "pyproject.toml") if core_layout else _source_version(source)
    dependency_inputs = _dependency_wheel_inputs(dependency_wheelhouse)
    if core_layout and (not dependency_inputs or not version.startswith("1.8.")):
        raise RuntimeError("scheduler-core release requires a 1.8 package and a pinned offline wheelhouse")
    if core_layout and subprocess.check_output(
        ["git", "-C", str(source), "status", "--porcelain", "--untracked-files=no"],
    ).strip():
        raise RuntimeError("scheduler-core release source has modified tracked files")
    if (universal_workload_ref is None) != (universal_workload_archive is None):
        raise RuntimeError("universal workload reference and archive must be supplied together")
    resource_ref = None
    resource_bytes = None
    if universal_workload_ref is not None:
        if universal_workload_ref.is_symlink() or universal_workload_archive.is_symlink():
            raise RuntimeError("universal workload build inputs must be regular files, not links")
        resource_ref = json.loads(universal_workload_ref.read_text(encoding="utf-8"))
        resource_bytes = universal_workload_archive.read_bytes()
        # This is a development build input, never a production import fallback.
        helper_path = source / "mcd_agent" / "universal_workload.py"
        spec = importlib.util.spec_from_file_location("mcd_build_universal_data", helper_path)
        helper = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(helper)
        selected = helper.selected_universal_resource(resource_ref)
        if Path(resource_ref["file"]).parts[0] != "resources":
            raise RuntimeError("universal workload data must occupy the resources payload namespace")
        helper.verify_universal_workload_archive(resource_bytes, selected)
    manifest_sha256 = ""
    with tempfile.TemporaryDirectory(prefix="mcd-runtime-build-") as tmp:
        tmp_path = Path(tmp)
        stage = tmp_path / "stage"
        stage.mkdir()
        if core_layout:
            staged_wheel, components = _build_core_layout(source, stage, tmp_path, source_commit)
        else:
            _copy_runtime_resources(source, stage)
            wheel = _build_wheel(source, tmp_path / "wheelhouse")
            wheel_stage = stage / "wheel"
            wheel_stage.mkdir()
            staged_wheel = wheel_stage / wheel.name
            shutil.copy2(wheel, staged_wheel)
        if resource_ref is not None:
            target = stage / resource_ref["file"]
            if target.exists() or target.is_symlink():
                raise RuntimeError("universal workload data collides with runtime payload")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(resource_bytes)
        dependency_fields = _copy_dependency_wheelhouse(stage, dependency_inputs)

        payload: dict[str, str] = {}
        for path in sorted(stage.rglob("*")):
            if path.is_file():
                payload[path.relative_to(stage).as_posix()] = _sha256(path)
        manifest = {
            "schema": MANIFEST_SCHEMA,
            "version": version,
            "source_commit": source_commit,
            "wheel": staged_wheel.relative_to(stage).as_posix(),
            "requirements": "requirements.txt",
            "payload_sha256": payload,
            "created_at": (
                subprocess.check_output(["git", "-C", str(source), "show", "-s", "--format=%cI", source_commit],
                                        text=True).strip()
                if core_layout else datetime.now(timezone.utc).isoformat()
            ),
        }
        manifest.update(dependency_fields)
        if core_layout:
            manifest.update(runtime_layout=SCHEDULER_CORE_LAYOUT, component_wheels=components)
        if sandbox:
            manifest["status"] = "sandbox_core_fixture"
        if resource_ref is not None:
            manifest["universal_workload_resource_ref"] = resource_ref
        manifest_path = stage / MANIFEST_NAME
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=True, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        manifest_sha256 = _sha256(manifest_path)

        forbidden = [
            str(path.relative_to(stage))
            for path in stage.rglob("*")
            if path.name in FORBIDDEN_TOP_LEVEL or path.parts and path.parts[0] in {"tests", "docs"}
        ]
        if forbidden:
            raise RuntimeError(f"runtime archive contains forbidden source material: {forbidden}")
        _write_deterministic_archive(stage, destination)

    receipt_path = destination.with_suffix(destination.suffix + ".receipt.json")
    receipt = {
        "schema": "mcd-runtime-package-receipt-v1",
        "lane": "local-qa" if sandbox else lane,
        "canonical_ref": lane_metadata["local_ref"],
        "remote_ref": lane_metadata["remote_ref"],
        "remote_readback": "not_applicable" if sandbox else "PASS",
        "version": version,
        "archive": destination.name,
        "archive_sha256": _sha256(destination),
        "manifest_sha256": manifest_sha256,
        "source_commit": source_commit,
        "source_archive_sha256": source_archive_sha256,
        "runtime_only": True,
        "forbidden_source_material": [],
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    if dependency_inputs:
        receipt["dependency_wheelhouse"] = {
            "path": "wheelhouse",
            "files": [{"path": "wheelhouse/" + path.name, "sha256": _sha256(path),
                       "size_bytes": path.stat().st_size} for path in dependency_inputs],
            "compatibility": "requires separate target-specific fresh-venv offline closure proof; no portability inferred",
        }
    if resource_ref is not None:
        receipt["universal_workload_resource"] = {
            "reference_sha256": _sha256(universal_workload_ref),
            "archive_sha256": resource_ref["sha256"],
            "archive_size_bytes": resource_ref["size_bytes"],
            "ref": resource_ref,
        }
    receipt_path.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return receipt_path


def main() -> int:
    if sys.version_info < (3, 10):
        raise RuntimeError("runtime archive build requires Python 3.10+ (the MCD runtime requirement)")
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--source-commit", default="")
    parser.add_argument("--source-archive-sha256", default="")
    parser.add_argument("--dependency-wheelhouse", type=Path)
    parser.add_argument("--universal-workload-ref", type=Path)
    parser.add_argument("--universal-workload-archive", type=Path)
    parser.add_argument("--scheduler-core", action="store_true", help="Build the separate 1.8 core and provider wheels")
    parser.add_argument("--sandbox-core", action="store_true", help="Build an explicitly local scheduler QA fixture")
    parser.add_argument(
        "--lane",
        choices=tuple(LANE_SPECS),
        default="stable",
        help="Stable 1.8 uses release/mcd-1.8 with --scheduler-core. Dev is an explicit 1.7.x lane.",
    )
    parser.add_argument(
        "--canonical-ref",
        help="Explicit Dev branch, such as refs/heads/codex/mcd-agent-https-operations.",
    )
    args = parser.parse_args()
    receipt = build(
        args.source,
        args.output,
        source_commit=args.source_commit,
        source_archive_sha256=args.source_archive_sha256,
        dependency_wheelhouse=args.dependency_wheelhouse,
        universal_workload_ref=args.universal_workload_ref,
        universal_workload_archive=args.universal_workload_archive,
        lane=args.lane,
        canonical_ref=args.canonical_ref,
        core_layout=args.scheduler_core,
        sandbox=args.sandbox_core,
    )
    print(receipt)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
