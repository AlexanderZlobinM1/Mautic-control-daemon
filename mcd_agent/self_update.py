from __future__ import annotations

from mcd_agent.mcc_transport import mcc_request

import hashlib
import csv
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
try:
    import tomllib  # type: ignore[attr-defined]
except ModuleNotFoundError:  # pragma: no cover - exercised by Python 3.10
    import tomli as tomllib  # type: ignore[no-redef]
from datetime import datetime, timezone
from typing import Any
from urllib import request
from urllib.error import HTTPError, URLError
import zipfile

from mcd_agent import __version__
from mcd_agent.backup import backup_lock_active
from mcd_agent.cluster_routing import cluster_route_targets
from mcd_agent.config import AgentConfig
from mcd_agent.hardware_profile import capture_profile_authority, restore_profile_authority
from mcd_agent.host_identity import resolve_agent_identity
from mcd_agent.state_backend import mysql_state_connection, mysql_state_enabled, mysql_state_table_names
from mcd_agent.version_identity import agent_version_payload, installed_agent_version, package_agent_version
from mcd_agent.update_admission import (
    create_update_admission_barrier,
    recover_stale_update_admission_barrier,
    remove_update_admission_barrier,
    scheduler_admission_lock,
    scheduler_pause_path,
    source_operation_lock_path,
)

try:
    import fcntl
except Exception:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

_CAMPAIGN_CONSOLE_COMMANDS = (
    "mautic:campaigns:trigger",
    "mautic:campaign:trigger",
    "mautic:campaigns:rebuild",
    "mautic:campaign:rebuild",
    "mautic:campaigns:update",
)
_CLUSTER_UPDATE_SYNC_KEY = "mcd_update_cluster"
_CLUSTER_UPDATE_DOWNLOAD_LOCK_TTL_SEC = 900
_CLUSTER_UPDATE_INSTALL_LOCK_TTL_SEC = 900
_CLUSTER_UPDATE_HEALTH_STALE_SEC = 300
_RUNTIME_MANIFEST_NAME = "mcd-runtime-manifest.json"
_RUNTIME_MANIFEST_SCHEMA = "mcd-runtime-package-v1"
_RUNTIME_REQUIRED_FILES = {
    "mcd_agent/__init__.py",
    "mcd_agent/daemon.py",
    "mcd_agent/state_push.py",
    "mcd_agent/mcd_control.py",
}
_RUNTIME_FORBIDDEN_TOP_LEVEL = {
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
_RUNTIME_MUTABLE_CACHE_DIRECTORIES = {"scenario"}
_RUNTIME_SCENARIO_TRANSACTION_RE = re.compile(r"\.(?:scenario-sync-[a-z0-9_]{8}|scenario-old-[0-9a-f]{16})")


def assert_production_runtime_origin(install_dir: str | Path = "/opt/mcd") -> None:
    """Fail closed when production resolves MCD from a source checkout."""
    root = Path(install_dir).resolve()
    if root != Path("/opt/mcd"):
        return
    forbidden = (root / "src").resolve()
    module_path = Path(__file__).resolve()
    try:
        module_path.relative_to(forbidden)
    except ValueError:
        pass
    else:
        raise RuntimeError("production MCD must not run from the forbidden checkout path")
    for entry in (os.environ.get("PYTHONPATH", "").split(os.pathsep) + list(sys.path)):
        if not entry:
            continue
        try:
            Path(entry).resolve().relative_to(forbidden)
        except ValueError:
            continue
        raise RuntimeError("production MCD must not use the forbidden checkout via PYTHONPATH or sys.path")


def _artifact_sha(plan: dict[str, Any]) -> str:
    """Return the catalog digest for an admitted runtime artifact."""
    return str(plan.get("sha256") or plan.get("artifact_sha256") or "").strip().lower()


def _artifact_identity(plan: dict[str, Any]) -> tuple[str, str]:
    """Identify a channel artifact by its immutable target and SHA.

    The package URL is transport metadata and may move between equivalent
    catalog mirrors.  The target plus digest is the channel pointer identity.
    """
    return (str(plan.get("target") or "").strip(), _artifact_sha(plan))


def _decision_has_artifact(decision: dict[str, Any]) -> bool:
    return bool(
        str(decision.get("target") or "").strip()
        and str(decision.get("package_url") or "").strip()
    )


def _decision_requires_sync(decision: dict[str, Any], installed: str) -> bool:
    """Use the assigned artifact, regardless of numeric version ordering."""
    target = str(decision.get("target") or "").strip()
    return bool(_decision_has_artifact(decision) and target != str(installed or "").strip())


def _revalidate_channel_plan(
    cfg: AgentConfig,
    plan: dict[str, Any],
) -> tuple[dict[str, Any] | None, str | None]:
    """Re-read the assigned channel immediately before a runtime mutation.

    Admission and apply are separate events.  If MCC changed the pointer in
    between (including a cross-line change such as 1.7 -> 1.6), the admitted
    plan is stale and must never be written.  The apply attempt fails closed;
    the next ordinary check acquires the fresh SHA-pinned channel plan. An
    unavailable or incomplete pointer also fails closed with no filesystem
    mutation.
    """
    if not _api_base(cfg):
        return dict(plan), None

    current = check_with_mcc(
        cfg,
        auto_update_enabled=bool(getattr(cfg, "mcd_auto_update_enabled", False)),
    )
    if not _decision_has_artifact(current):
        return None, "MCD update rejected: assigned channel has no published artifact"
    current_sha = _artifact_sha(current)
    if not current_sha:
        return None, "MCD update rejected: assigned channel artifact has no sha256"

    admitted_identity = _artifact_identity(plan)
    current_identity = _artifact_identity(current)
    if admitted_identity != current_identity:
        logging.warning(
            "MCD update admission changed before apply: admitted=%s current=%s; refusing stale write",
            admitted_identity,
            current_identity,
        )
        return None, (
            "MCD update deferred: channel artifact changed before apply "
            f"(admitted={admitted_identity[0]}:{admitted_identity[1] or '-'} "
            f"current={current_identity[0]}:{current_identity[1]})"
        )

    refreshed = dict(current)
    refreshed["status"] = "update"
    # Keep the session that owns the original admission when MCC does not
    # return a replacement session for the refreshed pointer.
    if not str(refreshed.get("session_id") or "").strip():
        refreshed["session_id"] = str(plan.get("session_id") or "").strip()
    return refreshed, None


def _state_path(cfg: AgentConfig) -> Path:
    return Path(cfg.state_db_path).parent / "mcd-self-update.json"


def _lock_path(cfg: AgentConfig) -> Path:
    return source_operation_lock_path(cfg)


def _runtime_source_dir(cfg: AgentConfig) -> Path:
    return Path(str(getattr(cfg, "mcd_install_dir", "/opt/mcd") or "/opt/mcd")) / "runtime"


def _legacy_update_blocker(cfg: AgentConfig) -> str | None:
    owner_path = _runtime_source_dir(cfg).parent / "etc" / "runtime-update-owner"
    try:
        owner = owner_path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError):
        return "runtime_update_owner_unreadable"
    if owner == "apt":
        return "runtime_update_owned_by_apt"
    if owner == "https":
        return "runtime_update_uses_registered_updater"
    return "runtime_update_owner_invalid"


def _version_payload_for_config(cfg: AgentConfig) -> dict[str, Any]:
    """Include source identity only when the managed runtime source exists."""
    runtime_dir = _runtime_source_dir(cfg)
    if runtime_dir.is_dir():
        return agent_version_payload(runtime_dir)
    return agent_version_payload()


def _read_state(cfg: AgentConfig) -> dict[str, Any]:
    p = _state_path(cfg)
    if not p.exists():
        return {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return raw
    except Exception:
        return {}
    return {}


def _write_state(cfg: AgentConfig, payload: dict[str, Any]) -> None:
    p = _state_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload, ensure_ascii=True, indent=2), encoding="utf-8")


def _clear_active_campaign_process_state(state: dict[str, Any]) -> None:
    state.pop("active_campaign_processes", None)
    state.pop("active_mautic_processes", None)


def _post_json(url: str, payload: dict[str, Any], token: str | None, timeout_sec: int = 10) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=True).encode("utf-8")
    req = mcc_request(url=url, data=data, method="POST", headers={"Content-Type": "application/json"})
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with request.urlopen(req, timeout=timeout_sec) as resp:
        body = (resp.read() or b"").decode("utf-8", errors="replace")
    raw = json.loads(body or "{}")
    return raw if isinstance(raw, dict) else {}


def _api_base(cfg: AgentConfig) -> str | None:
    if not getattr(cfg, "mcc_url", None):
        return None
    return str(cfg.mcc_url).rstrip("/")


def _update_policy(cfg: AgentConfig) -> str:
    p = (cfg.mcd_update_policy or "").strip().lower()
    if p in {"off", "lts", "approved", "test", "cluster", "dev"}:
        return p
    ch = (cfg.mcd_update_channel or "").strip().lower()
    if ch in {"stable", "approved"}:
        return "approved"
    if ch in {"rc", "test"}:
        return "test"
    if ch == "dev":
        return "dev"
    if ch == "lts":
        return "lts"
    if ch == "cluster":
        return "cluster"
    if ch == "off":
        return "off"
    return "approved"


def _active_mautic_processes(timeout_sec: int = 4) -> list[dict[str, Any]]:
    """Observe running Mautic consoles for status/adoption telemetry only.

    Ordinary Mautic/PHP work is deliberately not a self-update blocker. The
    supervisor is restarted with ``KillMode=process`` and re-adopts durable
    TaskStore work after startup. Update admission is lock/barrier based on
    MCD-owned critical operations instead of process-name heuristics.
    """
    stdout = ""
    has_elapsed = True
    for ps_args, elapsed_supported in (
        (["ps", "-eo", "pid=,etimes=,args="], True),
        (["ps", "-eo", "pid=,args="], False),
    ):
        try:
            proc = subprocess.run(
                ps_args,
                capture_output=True,
                text=True,
                timeout=max(1, int(timeout_sec)),
            )
        except Exception:
            continue
        if proc.returncode == 0:
            stdout = proc.stdout or ""
            has_elapsed = elapsed_supported
            break
    if not stdout:
        return []

    current_pid = os.getpid()
    rows: list[dict[str, Any]] = []
    for raw in stdout.splitlines():
        line = raw.strip()
        if not line:
            continue
        if "/bin/console" not in line and "/app/console" not in line:
            continue
        parts = line.split(None, 2 if has_elapsed else 1)
        if len(parts) < (3 if has_elapsed else 2):
            continue
        try:
            pid = int(parts[0])
            elapsed_sec = int(parts[1]) if has_elapsed else 0
        except Exception:
            continue
        if pid <= 0 or pid == current_pid:
            continue
        command = parts[2] if has_elapsed else parts[1]
        argv0 = command.split(None, 1)[0] if command else ""
        exe = Path(argv0).name.lower()
        # Keep only the actual PHP console leaf in telemetry. A wrapper
        # waiting on flock/timeout/sudo is not itself a Mautic process, and
        # neither this observation nor the process age is an update blocker.
        if not (exe == "php" or exe.startswith("php")):
            continue
        rows.append({"pid": pid, "elapsed_sec": elapsed_sec, "cmd": command[:500]})
    return rows


def _active_campaign_processes(timeout_sec: int = 4) -> list[dict[str, Any]]:
    """Return the campaign subset for backwards-compatible status reporting."""
    return [
        process
        for process in _active_mautic_processes(timeout_sec)
        if any(command in str(process.get("cmd", "")) for command in _CAMPAIGN_CONSOLE_COMMANDS)
    ]


def check_with_mcc(cfg: AgentConfig, *, auto_update_enabled: bool) -> dict[str, Any]:
    if blocker := _legacy_update_blocker(cfg):
        return {"status": "disabled", "reason": blocker}
    base = _api_base(cfg)
    if not base:
        return {"status": "disabled", "reason": "mcc_url_not_set"}
    ident = resolve_agent_identity(cfg)
    payload = {
        "hostname": str(ident.get("effective_hostname") or ""),
        "mcc_host_name": str(ident.get("effective_mcc_host_name") or ""),
        "agent_hostname": str(ident.get("local_hostname") or ""),
        "configured_host_name": str(ident.get("configured_host_name") or ""),
        "auto_update_enabled": bool(auto_update_enabled),
        "update_policy": _update_policy(cfg),
        "allow_test_build": bool(cfg.mcd_update_allow_test_build),
        "config_sha256": cfg.config_sha256,
    }
    payload.update(_version_payload_for_config(cfg))
    url = base + "/api/v1/agent/update/check"
    try:
        out = _post_json(url, payload, cfg.mcc_token, timeout_sec=12)
        out.setdefault("status", "error")
        return out
    except HTTPError as e:
        return {"status": "error", "reason": f"http_{e.code}"}
    except URLError as e:
        return {"status": "error", "reason": f"urlerror:{e.reason}"}
    except Exception as e:
        return {"status": "error", "reason": str(e)}


def release_session(cfg: AgentConfig, session_id: str, *, result_status: str, result_message: str, new_version: str) -> None:
    base = _api_base(cfg)
    if not base or not session_id:
        return
    ident = resolve_agent_identity(cfg)
    payload = {
        "session_id": session_id,
        "hostname": str(ident.get("effective_hostname") or ""),
        "mcc_host_name": str(ident.get("effective_mcc_host_name") or ""),
        "agent_hostname": str(ident.get("local_hostname") or ""),
        "configured_host_name": str(ident.get("configured_host_name") or ""),
        "result_status": result_status,
        "result_message": result_message,
        "new_version": new_version,
    }
    url = base + "/api/v1/agent/update/release"
    try:
        _post_json(url, payload, cfg.mcc_token, timeout_sec=8)
    except Exception:
        return


def _download_package(url: str, dst: Path, token: str | None) -> None:
    req = mcc_request(url)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with request.urlopen(req, timeout=30) as resp:
        dst.write_bytes(resp.read())


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _update_archive_path(target: str) -> Path:
    return Path("/opt/mcd") / "var" / "updates" / f"mcd-agent-{target}.tar.gz"


def _ensure_update_archive(cfg: AgentConfig, plan: dict[str, Any]) -> Path:
    target = str(plan.get("target", "")).strip()
    package_url = str(plan.get("package_url", "")).strip()
    if not target or not package_url:
        raise RuntimeError("invalid plan: target/package_url is required")
    archive_path = _update_archive_path(target)
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    expected_sha = str(plan.get("sha256", "")).strip().lower()
    if archive_path.exists() and expected_sha:
        actual = _sha256_file(archive_path).lower()
        if actual == expected_sha:
            return archive_path
        archive_path.unlink(missing_ok=True)
    tmp_path = archive_path.with_suffix(archive_path.suffix + ".tmp")
    tmp_path.unlink(missing_ok=True)
    _download_package(package_url, tmp_path, cfg.mcc_token)
    if expected_sha:
        actual = _sha256_file(tmp_path).lower()
        if actual != expected_sha:
            tmp_path.unlink(missing_ok=True)
            raise RuntimeError(f"sha256 mismatch expected={expected_sha} actual={actual}")
    os.replace(tmp_path, archive_path)
    return archive_path


def _copytree_ignore_artifacts(_src_dir: str, names: list[str]) -> set[str]:
    ignored: set[str] = set()
    for name in names:
        lower = name.lower()
        if name.startswith("._") or name.startswith(".__"):
            ignored.add(name)
            continue
        if name in {"__pycache__", ".git", ".pytest_cache", ".mypy_cache"}:
            ignored.add(name)
            continue
        if lower in {".ds_store"}:
            ignored.add(name)
            continue
        if lower.startswith(".venv"):
            ignored.add(name)
            continue
    return ignored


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


def _runtime_manifest(
    source_dir: Path,
    *,
    allow_runtime_cache: bool = False,
) -> dict[str, Any] | None:
    """Read and verify the detached runtime payload manifest.

    Every listed payload hash and the absence of checkout material are
    verified fail-closed before installation or rollback adoption. Callers
    require this manifest; missing metadata never permits source installation.
    """
    path = source_dir / _RUNTIME_MANIFEST_NAME
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise RuntimeError(f"runtime manifest is unreadable: {path}: {exc}") from exc
    if not isinstance(raw, dict) or str(raw.get("schema") or "") != _RUNTIME_MANIFEST_SCHEMA:
        raise RuntimeError(f"unsupported runtime manifest schema: {path}")
    version = str(raw.get("version") or "").strip()
    wheel_name = str(raw.get("wheel") or "").strip()
    requirements_name = str(raw.get("requirements") or "").strip()
    payload = raw.get("payload_sha256")
    if not version or not wheel_name or not requirements_name or not isinstance(payload, dict):
        raise RuntimeError(f"runtime manifest is incomplete: {path}")

    root = source_dir.resolve()

    def safe_path(raw_name: str) -> Path:
        candidate = (source_dir / raw_name).resolve()
        try:
            candidate.relative_to(root)
        except ValueError as exc:
            raise RuntimeError(f"runtime manifest path escapes staging root: {raw_name}") from exc
        return candidate

    listed_files: set[str] = set()
    for rel_name, expected in payload.items():
        rel = str(rel_name or "").strip()
        expected_sha = str(expected or "").strip().lower()
        candidate = safe_path(rel)
        if not candidate.is_file() or not re.fullmatch(r"[0-9a-f]{64}", expected_sha):
            raise RuntimeError(f"runtime manifest payload is invalid: {rel}")
        actual = _sha256_file(candidate).lower()
        if actual != expected_sha:
            raise RuntimeError(f"runtime manifest payload checksum mismatch: {rel}")
        listed_files.add(rel)

    # Sync builds a complete replacement beside scenario/, then atomically
    # swaps it. These transport transactions are not release payloads and are
    # never preserved across an agent update. Detached packages still reject
    # them, exactly as they reject the active mutable scenario cache.
    cache_names = _RUNTIME_MUTABLE_CACHE_DIRECTORIES | {
        entry.name for entry in source_dir.iterdir()
        if _RUNTIME_SCENARIO_TRANSACTION_RE.fullmatch(entry.name)
    }
    for name in cache_names:
        cache = source_dir / name
        if not cache.exists() and not cache.is_symlink():
            continue
        if not allow_runtime_cache:
            raise RuntimeError(f"runtime package contains mutable cache directory: {name}")
        if cache.is_symlink() or not cache.is_dir():
            raise RuntimeError(f"runtime mutable cache path is invalid: {name}")

    actual_files = {
        path.relative_to(source_dir).as_posix()
        for path in source_dir.rglob("*")
        if path.is_file()
        and path.name != _RUNTIME_MANIFEST_NAME
        and "__pycache__" not in path.parts
        and path.suffix != ".pyc"
        and not (
            allow_runtime_cache and (
                path.relative_to(source_dir).parts[0] in _RUNTIME_MUTABLE_CACHE_DIRECTORIES
                or _RUNTIME_SCENARIO_TRANSACTION_RE.fullmatch(path.relative_to(source_dir).parts[0])
            )
        )
    }
    unlisted = sorted(actual_files - listed_files)
    if unlisted:
        raise RuntimeError(f"runtime manifest has unlisted payload files: {unlisted[:8]}")
    missing_required = sorted(_RUNTIME_REQUIRED_FILES - listed_files)
    if missing_required:
        raise RuntimeError(f"runtime manifest is missing required import files: {missing_required}")

    for forbidden in _RUNTIME_FORBIDDEN_TOP_LEVEL:
        if (source_dir / forbidden).exists():
            raise RuntimeError(f"runtime-only payload contains source checkout material: {forbidden}")

    wheel_path = safe_path(wheel_name)
    requirements_path = safe_path(requirements_name)
    if not wheel_path.is_file() or not requirements_path.is_file():
        raise RuntimeError("runtime manifest points to missing wheel or requirements")
    package_root = source_dir / "mcd_agent"
    if not (package_root / "__init__.py").is_file():
        raise RuntimeError("runtime-only payload is missing mcd_agent package")
    _runtime_dependency_wheelhouse(source_dir, raw)
    ref = raw.get("universal_workload_resource_ref")
    if ref is not None:
        from mcd_agent.universal_workload import selected_universal_resource, verify_universal_workload_archive
        selected = selected_universal_resource(ref)
        if payload.get(ref["file"]) != ref["sha256"]:
            raise RuntimeError("runtime manifest does not bind the selected universal resource payload")
        verify_universal_workload_archive(safe_path(ref["file"]).read_bytes(), selected)
    return raw


def _runtime_wheel(source_dir: Path, *, allow_runtime_cache: bool = False) -> Path | None:
    manifest = _runtime_manifest(source_dir, allow_runtime_cache=allow_runtime_cache)
    if manifest is None:
        return None
    raw_name = str(manifest.get("wheel") or "").strip()
    return (source_dir / raw_name).resolve()


def _runtime_requirements(source_dir: Path, *, allow_runtime_cache: bool = False) -> Path:
    manifest = _runtime_manifest(source_dir, allow_runtime_cache=allow_runtime_cache)
    if manifest is None:
        raise RuntimeError("runtime-only dependency sync requires a verified manifest")
    return (source_dir / str(manifest["requirements"])).resolve()


def _write_runtime_package_receipt(
    install_dir: Path,
    source_dir: Path,
    wheel_path: Path,
    *,
    package_version: str,
    imported_path: str,
    allow_runtime_cache: bool = False,
) -> None:
    manifest_path = source_dir / _RUNTIME_MANIFEST_NAME
    manifest = _runtime_manifest(source_dir, allow_runtime_cache=allow_runtime_cache) or {}
    receipt = {
        "schema": "mcd-runtime-package-receipt-v1",
        "runtime_only": True,
        "package_version": package_version,
        "source_version": str(manifest.get("version") or ""),
        "source_commit": str(manifest.get("source_commit") or ""),
        "source_archive_sha256": str(manifest.get("source_archive_sha256") or ""),
        "source_tree": str(source_dir),
        "wheel": str(wheel_path),
        "wheel_sha256": _sha256_file(wheel_path),
        "manifest": str(manifest_path),
        "manifest_sha256": _sha256_file(manifest_path),
        "requirements_sha256": _sha256_file(
            _runtime_requirements(source_dir, allow_runtime_cache=allow_runtime_cache)
        ),
        "imported_path": str(Path(imported_path).resolve()),
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "forbidden_source_material": [],
    }
    destination = install_dir / "var" / "runtime-package-receipt.json"
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(receipt, ensure_ascii=True, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, destination)


def _isolated_venv_env() -> dict[str, str]:
    """Run venv probes without path injection from an invalid legacy service."""
    env = os.environ.copy()
    # Child venv probes must resolve mcd_agent from site-packages. Clearing
    # inherited path injection also repairs a stale unit or wrapper contract.
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)
    return env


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


def _remove_agent_editable_artifacts(site_dir: Path, source_dir: Path) -> list[str]:
    """Remove stale editable-install hooks that can shadow site-packages."""
    source_roots = {
        str(source_dir),
        str(source_dir.resolve()),
        str(source_dir / "mcd_agent"),
        str((source_dir / "mcd_agent").resolve()),
    }
    removed: list[str] = []
    for candidate in sorted(site_dir.iterdir()):
        name = candidate.name.lower()
        is_agent_hook = name in {"mcd_agent.egg-link", "mcd-agent.egg-link"}
        is_agent_hook = is_agent_hook or (
            name.startswith("__editable__")
            and ("mcd_agent" in name or "mcd-agent" in name)
        )
        if candidate.suffix.lower() == ".pth" and candidate.is_file():
            try:
                content = candidate.read_text(encoding="utf-8")
            except OSError:
                content = ""
            if any(root in content for root in source_roots):
                lines = [line for line in content.splitlines(keepends=True) if line.strip() not in source_roots]
                if lines:
                    candidate.write_text("".join(lines), encoding="utf-8")
                    removed.append(candidate.name)
                    continue
                is_agent_hook = True
        if not is_agent_hook:
            continue
        if candidate.is_dir() and not candidate.is_symlink():
            shutil.rmtree(candidate)
        else:
            candidate.unlink(missing_ok=True)
        removed.append(candidate.name)
    return removed


def _extract_archive_to_dir(archive_path: Path, dst_dir: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="mcd-self-update-") as td:
        td_path = Path(td)
        with tarfile.open(archive_path, "r:*") as tf:
            base = td_path.resolve()
            for member in tf.getmembers():
                target = (td_path / member.name).resolve()
                if target != base and base not in target.parents:
                    raise RuntimeError(f"update archive path escapes staging root: {member.name}")
            tf.extractall(td_path)
        entries = [x for x in td_path.iterdir() if not x.name.startswith(".")]
        root = entries[0] if len(entries) == 1 and entries[0].is_dir() else td_path
        if not any(root.iterdir()):
            raise RuntimeError("update archive is empty")
        if dst_dir.exists():
            shutil.rmtree(dst_dir)
        shutil.copytree(
            root,
            dst_dir,
            symlinks=True,
            ignore=_copytree_ignore_artifacts,
        )
        # A runtime-only release carries a detached manifest and wheel.  Verify
        # it immediately after extraction, before any source switch or
        # dependency/package mutation can occur.
        manifest = _runtime_manifest(dst_dir)
        if manifest is None:
            raise RuntimeError("source checkout updates are forbidden; runtime manifest is required")
        if "component_wheels" in manifest:
            raise RuntimeError("runtime component wheel set requires the component-aware bootstrap bridge")


def _install_requirements_for_staged_source(install_dir: Path, staged_src_dir: Path) -> None:
    req = _runtime_requirements(staged_src_dir)
    if not req.exists():
        logging.info("MCD self-update: requirements.txt not found in staged source, skip dependency sync")
        return
    venv_python = install_dir / "venv" / "bin" / "python"
    if not venv_python.exists():
        raise RuntimeError(f"venv python not found: {venv_python}")
    _ensure_venv_pip(venv_python)
    cmd = [
        str(venv_python),
        "-m",
        "pip",
        "install",
        "--disable-pip-version-check",
        "--no-input",
        "-r",
        str(req),
    ]
    manifest = _runtime_manifest(staged_src_dir)
    wheelhouse = _runtime_dependency_wheelhouse(staged_src_dir, manifest) if manifest else None
    if wheelhouse is not None:
        cmd[6:6] = ["--no-index", "--find-links", str(wheelhouse), "--only-binary=:all:"]
    proc = subprocess.run(cmd, cwd="/", capture_output=True, text=True, env=_isolated_venv_env())
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "pip install failed").strip()
        raise RuntimeError(f"dependency install failed: {detail}")


def _runtime_import_probe(venv_python: Path, *, extra_path: Path | None = None) -> dict[str, Any]:
    code = (
        "import hashlib, importlib.metadata as m, json, pathlib, sys; "
        "import mcd_agent, mcd_agent.daemon as d; "
        "p=pathlib.Path(d.__file__).resolve(); h=hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else ''; "
        "print(json.dumps({'package_version':str(m.version('mcd-agent') or ''),"
        "'imported_version':str(getattr(mcd_agent,'__version__','') or ''),"
        "'imported_path':str(pathlib.Path(mcd_agent.__file__).resolve()),"
        "'daemon_sha256':h}, sort_keys=True))"
    )
    env = _isolated_venv_env()
    if extra_path is not None:
        env["PYTHONPATH"] = str(extra_path)
    proc = subprocess.run(
        [str(venv_python), "-c", code],
        cwd="/",
        env=env,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "runtime import probe failed").strip()
        raise RuntimeError(f"runtime import probe failed: {detail}")
    try:
        payload = json.loads((proc.stdout or "").strip().splitlines()[-1])
    except (ValueError, IndexError) as exc:
        raise RuntimeError("runtime import probe returned invalid JSON") from exc
    if not isinstance(payload, dict):
        raise RuntimeError("runtime import probe returned a non-object")
    return payload


def _remove_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path)


def _copy_path(source: Path, destination: Path) -> None:
    if source.is_symlink():
        destination.symlink_to(os.readlink(source))
    elif source.is_dir():
        shutil.copytree(source, destination, symlinks=True)
    else:
        shutil.copy2(source, destination)


def _owned_package_paths(site_dir: Path) -> set[str]:
    """Read package-owned paths from installed MCD RECORD files."""
    owned: set[str] = set()
    for metadata in sorted(site_dir.glob("mcd_agent-*.dist-info")):
        record = metadata / "RECORD"
        if not record.is_file():
            continue
        try:
            with record.open(newline="", encoding="utf-8") as handle:
                for row in csv.reader(handle):
                    if not row:
                        continue
                    raw = str(row[0] or "").replace("\\", "/").lstrip("./")
                    if raw.startswith("mcd_agent/"):
                        owned.add(raw)
        except (OSError, csv.Error):
            continue
    return owned


def _merge_unowned_package_files(old_package: Path, new_package: Path, owned: set[str]) -> None:
    """Carry forward files not owned by the previous MCD distribution."""
    if not old_package.is_dir() or not new_package.is_dir():
        return
    for candidate in sorted(old_package.rglob("*")):
        if not candidate.is_file() and not candidate.is_symlink():
            continue
        relative = candidate.relative_to(old_package).as_posix()
        if f"mcd_agent/{relative}" in owned:
            continue
        destination = new_package / relative
        if destination.exists() or destination.is_symlink():
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        if candidate.is_symlink():
            destination.symlink_to(os.readlink(candidate))
        else:
            shutil.copy2(candidate, destination)


def _install_agent_package_from_runtime_wheel(
    install_dir: Path,
    source_dir: Path,
    wheel_path: Path,
    *,
    allow_runtime_cache: bool = False,
) -> None:
    """Install a verified wheel transactionally into the managed venv."""
    manifest = _runtime_manifest(source_dir, allow_runtime_cache=allow_runtime_cache) or {}
    if "component_wheels" in manifest:
        raise RuntimeError("runtime component wheel set requires the component-aware bootstrap bridge")
    venv_python = install_dir / "venv" / "bin" / "python"
    if not venv_python.exists():
        raise RuntimeError(f"venv python not found: {venv_python}")
    _ensure_venv_pip(venv_python)
    site_proc = subprocess.run(
        [
            str(venv_python),
            "-c",
            "import site, sysconfig; paths = site.getsitepackages(); print(paths[0] if paths else sysconfig.get_paths()['purelib'])",
        ],
        env=_isolated_venv_env(),
        capture_output=True,
        text=True,
    )
    if site_proc.returncode != 0:
        detail = (site_proc.stderr or site_proc.stdout or "cannot locate venv site-packages").strip()
        raise RuntimeError(f"venv site-packages lookup failed: {detail}")
    site_dir = Path((site_proc.stdout or "").strip())
    if not site_dir.is_dir():
        raise RuntimeError(f"venv site-packages directory not found: {site_dir}")
    expected_ver = str(manifest.get("version") or "").strip()
    payload_hashes = manifest.get("payload_sha256") if isinstance(manifest.get("payload_sha256"), dict) else {}
    expected_daemon = str(payload_hashes.get("mcd_agent/daemon.py") or "").strip().lower()
    transaction = Path(tempfile.mkdtemp(prefix=f".mcd-agent-install-{os.getpid()}-", dir=str(site_dir)))
    stage = transaction / "stage"
    backup = transaction / "backup"
    stage.mkdir()
    backup.mkdir()
    mutation_started = False
    try:
        proc = subprocess.run(
            [
                str(venv_python), "-m", "pip", "install", "--disable-pip-version-check",
                "--no-input", "--no-cache-dir", "--no-deps", "--upgrade", "--target",
                str(stage), str(wheel_path),
            ],
            cwd="/", capture_output=True, text=True, env=_isolated_venv_env(),
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "runtime wheel staging failed").strip()
            raise RuntimeError(f"runtime wheel staging failed: {detail}")
        staged_probe = _runtime_import_probe(venv_python, extra_path=stage)
        if expected_ver and (staged_probe.get("package_version") != expected_ver or staged_probe.get("imported_version") != expected_ver):
            raise RuntimeError(
                f"staged runtime version mismatch expected={expected_ver} "
                f"metadata={staged_probe.get('package_version')} imported={staged_probe.get('imported_version')}"
            )
        if expected_daemon and str(staged_probe.get("daemon_sha256") or "").lower() != expected_daemon:
            raise RuntimeError(
                f"staged runtime daemon hash mismatch expected={expected_daemon} "
                f"actual={staged_probe.get('daemon_sha256')}"
            )
        staged_entries = [stage / "mcd_agent", *sorted(stage.glob("mcd_agent-*.dist-info"))]
        if not staged_entries[0].is_dir() or len(staged_entries) < 2:
            raise RuntimeError("staged runtime wheel has incomplete MCD package payload")
        old_owned = _owned_package_paths(site_dir)
        old_entries = [site_dir / "mcd_agent", *sorted(site_dir.glob("mcd_agent-*.dist-info"))]
        for old in old_entries:
            if old.exists() or old.is_symlink():
                _copy_path(old, backup / old.name)
        mutation_started = True
        for old in old_entries:
            _remove_path(old)
        for new in staged_entries:
            os.replace(new, site_dir / new.name)
        _merge_unowned_package_files(backup / "mcd_agent", site_dir / "mcd_agent", old_owned)
        verify = _runtime_import_probe(venv_python)
        expected_path = str((site_dir / "mcd_agent" / "__init__.py").resolve())
        if expected_ver and (verify.get("package_version") != expected_ver or verify.get("imported_version") != expected_ver):
            raise RuntimeError(
                f"installed runtime version mismatch expected={expected_ver} "
                f"metadata={verify.get('package_version')} imported={verify.get('imported_version')}"
            )
        if Path(str(verify.get("imported_path") or "")).resolve() != Path(expected_path):
            raise RuntimeError(
                f"installed runtime path mismatch expected={expected_path} imported={verify.get('imported_path')}"
            )
        if str(source_dir.resolve()) in str(Path(str(verify.get("imported_path") or "")).resolve()):
            raise RuntimeError(f"installed runtime is shadowed by source tree: {verify.get('imported_path')}")
        if expected_daemon and str(verify.get("daemon_sha256") or "").lower() != expected_daemon:
            raise RuntimeError(
                f"installed runtime daemon hash mismatch expected={expected_daemon} "
                f"actual={verify.get('daemon_sha256')}"
            )
        removed_hooks = _remove_agent_editable_artifacts(site_dir, source_dir)
        if removed_hooks:
            logging.info("MCD self-update: removed stale editable package hooks: %s", removed_hooks)
        _write_runtime_package_receipt(
            install_dir, source_dir, wheel_path,
            package_version=str(verify.get("package_version") or ""),
            imported_path=str(verify.get("imported_path") or ""),
            allow_runtime_cache=allow_runtime_cache,
        )
    except Exception:
        if mutation_started:
            _remove_path(site_dir / "mcd_agent")
            for current in sorted(site_dir.glob("mcd_agent-*.dist-info")):
                _remove_path(current)
            for old in sorted(backup.iterdir()):
                _copy_path(old, site_dir / old.name)
        raise
    finally:
        if transaction.exists():
            shutil.rmtree(transaction)


def _install_agent_package_for_source(install_dir: Path, source_dir: Path) -> None:
    """Install only a verified detached runtime wheel, never a project checkout."""
    allow_runtime_cache = source_dir.resolve() == (install_dir / "runtime").resolve()
    runtime_wheel = _runtime_wheel(source_dir, allow_runtime_cache=allow_runtime_cache)
    if runtime_wheel is None:
        raise RuntimeError("runtime-only update requires a verified manifest and wheel; source checkout installation is forbidden")
    _install_agent_package_from_runtime_wheel(
        install_dir,
        source_dir,
        runtime_wheel,
        allow_runtime_cache=allow_runtime_cache,
    )


def _preserve_runtime_cache(source_dir: Path, destination_dir: Path) -> list[str]:
    """Carry independently verified mutable artifact caches across a runtime swap."""
    preserved: list[str] = []
    for name in sorted(_RUNTIME_MUTABLE_CACHE_DIRECTORIES):
        source = source_dir / name
        if not source.exists() and not source.is_symlink():
            continue
        if source.is_symlink() or not source.is_dir():
            raise RuntimeError(f"runtime mutable cache path is invalid: {name}")
        for candidate in source.rglob("*"):
            if candidate.is_symlink():
                raise RuntimeError(f"runtime mutable cache contains a symlink: {name}")
        destination = destination_dir / name
        if destination.exists() or destination.is_symlink():
            raise RuntimeError(f"runtime package collides with mutable cache directory: {name}")
        shutil.copytree(source, destination, symlinks=False)
        preserved.append(name)
    return preserved


def _migrate_forbidden_runtime_includes(
    config_path: str,
    install_dir: Path,
    runtime_dir: Path,
) -> dict[str, Any]:
    """Rewrite only exact managed default includes from src to runtime."""
    if not str(config_path or "").strip():
        return {"changed": False, "replacements": []}
    path = Path(config_path)
    if not path.is_file():
        return {"changed": False, "replacements": []}
    text = path.read_text(encoding="utf-8")
    try:
        root = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise RuntimeError(f"cannot migrate runtime includes in invalid TOML: {path}: {exc}") from exc
    include = root.get("include") if isinstance(root, dict) else None
    files = include.get("files", []) if isinstance(include, dict) else []
    if not isinstance(files, list):
        raise RuntimeError(f"include.files must be an array before runtime activation: {path}")
    forbidden_root = (install_dir / "src" / "etc").resolve()
    runtime_root = (runtime_dir / "etc").resolve()
    allowed = {"mcd-agent.system.example.toml", "mcd-agent.operator.example.toml"}
    replacements: list[dict[str, str]] = []
    updated = text
    for raw in files:
        if not isinstance(raw, str) or not raw.strip():
            continue
        declared = Path(raw)
        resolved = declared.resolve() if declared.is_absolute() else (path.parent / declared).resolve()
        if resolved.parent != forbidden_root or resolved.name not in allowed:
            continue
        successor = runtime_root / resolved.name
        if not successor.is_file() or successor.is_symlink():
            raise RuntimeError(f"verified runtime default include is missing: {successor}")
        replacement = str(successor) if declared.is_absolute() else os.path.relpath(successor, path.parent)
        old_double = json.dumps(raw)
        old_single = "'" + raw.replace("'", "\\'") + "'"
        if old_double in updated:
            updated = updated.replace(old_double, json.dumps(replacement), 1)
        elif old_single in updated:
            updated = updated.replace(old_single, "'" + replacement.replace("'", "\\'") + "'", 1)
        else:
            raise RuntimeError(f"cannot rewrite exact managed runtime include: {raw}")
        replacements.append({"from": raw, "to": replacement})
    if updated != text:
        mode = path.stat().st_mode & 0o777
        temporary = path.with_name(f".{path.name}.runtime-includes-{os.getpid()}.tmp")
        temporary.write_text(updated, encoding="utf-8")
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    return {"changed": updated != text, "replacements": replacements}


def _ensure_venv_pip(venv_python: Path) -> None:
    env = _isolated_venv_env()
    probe = subprocess.run(
        [str(venv_python), "-m", "pip", "--version"],
        cwd="/",
        capture_output=True,
        text=True,
        env=env,
    )
    if probe.returncode == 0:
        return
    proc = subprocess.run(
        [str(venv_python), "-m", "ensurepip", "--upgrade"],
        cwd="/",
        capture_output=True,
        text=True,
        env=env,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "ensurepip failed").strip()
        raise RuntimeError(f"pip bootstrap failed: {detail}")


def _agent_package_sync_needed(source_ver: str | None = None) -> bool:
    source = str(source_ver or installed_agent_version() or "").strip()
    if not source:
        return False
    package = package_agent_version()
    return package != source


def _repair_agent_package_sync(install_dir: Path, source_dir: Path) -> str:
    before = package_agent_version() or "-"
    _install_agent_package_for_source(install_dir, source_dir)
    after = package_agent_version() or "-"
    return f"agent package sync repaired: package={before}->{after}"


def _pre_switch_smoke_check(install_dir: Path, staged_src_dir: Path) -> None:
    venv_python = install_dir / "venv" / "bin" / "python"
    if not venv_python.exists():
        raise RuntimeError(f"venv python not found: {venv_python}")

    runtime_wheel = _runtime_wheel(staged_src_dir)
    if runtime_wheel is not None:
        try:
            with zipfile.ZipFile(runtime_wheel) as wheel:
                names = [name.rstrip("/") for name in wheel.namelist()]
                if "mcd_agent/__init__.py" not in names:
                    raise RuntimeError("runtime wheel is missing mcd_agent/__init__.py")
                wheel_roots = {name.split("/", 1)[0] for name in names if name}
                forbidden = wheel_roots & {"tests", "docs", "README.md", "ALGORITHM.md", "TEST_ALGORITHM.md"}
                if forbidden:
                    raise RuntimeError(f"runtime wheel contains forbidden source material: {sorted(forbidden)}")
        except zipfile.BadZipFile as exc:
            raise RuntimeError(f"runtime wheel is unreadable: {runtime_wheel}") from exc

    compile_proc = subprocess.run(
        [str(venv_python), "-m", "compileall", "-q", str(staged_src_dir)],
        env=_isolated_venv_env(),
        capture_output=True,
        text=True,
    )
    if compile_proc.returncode != 0:
        detail = (compile_proc.stderr or compile_proc.stdout or "compileall failed").strip()
        raise RuntimeError(f"pre-switch smoke failed (compileall): {detail}")

    smoke_script = f"""
import importlib
import pathlib
import sys

root = pathlib.Path({str(staged_src_dir)!r})
sys.path.insert(0, str(root))
for mod in (
    "mcd_agent",
    "mcd_agent.config",
    "mcd_agent.backup",
    "mcd_agent.self_update",
    "mcd_agent.daemon",
    "mcd_agent.cli",
):
    importlib.import_module(mod)

backup = importlib.import_module("mcd_agent.backup")
if not hasattr(backup, "backup_lock_active"):
    raise RuntimeError("backup_lock_active is missing in staged mcd_agent.backup")
"""
    smoke_proc = subprocess.run(
        [str(venv_python), "-c", smoke_script],
        env=_isolated_venv_env(),
        capture_output=True,
        text=True,
    )
    if smoke_proc.returncode != 0:
        detail = (smoke_proc.stderr or smoke_proc.stdout or "import smoke failed").strip()
        raise RuntimeError(f"pre-switch smoke failed (import): {detail}")
    # compileall/import smoke are validation-only. Do not leave generated
    # bytecode in the verified runtime artifact cache.
    for cache_dir in sorted(staged_src_dir.rglob("__pycache__"), reverse=True):
        if cache_dir.is_dir():
            shutil.rmtree(cache_dir, ignore_errors=True)
    for pyc in staged_src_dir.rglob("*.pyc"):
        if pyc.is_file():
            pyc.unlink(missing_ok=True)


def _restart_service_async() -> None:
    # Detached restart: current process can finish response and be replaced by systemd.
    subprocess.Popen(
        ["bash", "-lc", "(sleep 1; systemctl restart mcd) >/dev/null 2>&1 &"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _ensure_mcd_service_kill_mode(
    unit_path: Path = Path("/etc/systemd/system/mcd.service"),
) -> bool:
    """Keep Mautic workers alive while the MCD supervisor is restarted."""
    if not unit_path.exists():
        return False
    dropin_dir = unit_path.parent / f"{unit_path.name}.d"
    paths = [unit_path]
    if dropin_dir.is_dir():
        paths.extend(sorted(dropin_dir.glob("*.conf")))

    changes: dict[Path, tuple[str, str, int]] = {}
    for path in paths:
        original = path.read_text(encoding="utf-8")
        lines = original.splitlines(keepends=True)
        found_kill_mode = False
        updated_lines: list[str] = []
        for line in lines:
            if line.lstrip().startswith("KillMode="):
                newline = "\n" if line.endswith("\n") else ""
                updated_lines.append("KillMode=process" + newline)
                found_kill_mode = True
            else:
                updated_lines.append(line)
        updated = "".join(updated_lines)
        if path == unit_path and not found_kill_mode:
            marker = "[Service]\n"
            if marker not in updated:
                raise RuntimeError(f"MCD systemd unit has no Service section: {unit_path}")
            updated = updated.replace(marker, marker + "KillMode=process\n", 1)
        if updated != original:
            changes[path] = (original, updated, path.stat().st_mode)
    if not changes:
        return False

    written: list[Path] = []
    tmp_paths: list[Path] = []
    try:
        for path, (_original, updated, mode) in changes.items():
            tmp_path = path.with_suffix(path.suffix + ".tmp")
            tmp_paths.append(tmp_path)
            tmp_path.write_text(updated, encoding="utf-8")
            tmp_path.chmod(mode)
            os.replace(tmp_path, path)
            written.append(path)
        proc = subprocess.run(["systemctl", "daemon-reload"], capture_output=True, text=True)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "systemctl daemon-reload failed").strip()
            raise RuntimeError(f"MCD systemd unit migration failed: {detail}")
    except Exception:
        for path in written:
            original, _updated, mode = changes[path]
            path.write_text(original, encoding="utf-8")
            path.chmod(mode)
        subprocess.run(["systemctl", "daemon-reload"], capture_output=True, text=True)
        raise
    finally:
        for tmp_path in tmp_paths:
            tmp_path.unlink(missing_ok=True)
    return True


def _acquire_update_lock(cfg: AgentConfig, *, blocking: bool) -> Any | None:
    lock_p = _lock_path(cfg)
    lock_p.parent.mkdir(parents=True, exist_ok=True)
    lock_f = lock_p.open("w", encoding="utf-8")
    try:
        if fcntl is not None:
            op = fcntl.LOCK_EX
            if not blocking:
                op |= fcntl.LOCK_NB
            fcntl.flock(lock_f.fileno(), op)
        return lock_f
    except Exception:
        try:
            lock_f.close()
        except Exception:
            pass
        return None


def _release_update_lock(lock_f: Any | None) -> None:
    if lock_f is None:
        return
    try:
        if fcntl is not None:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)
    except Exception:
        pass
    try:
        lock_f.close()
    except Exception:
        pass


def _safe_mtime(path: Path, fallback: int) -> int:
    try:
        return int(path.stat().st_mtime)
    except Exception:
        return fallback


def _remove_path(path: Path) -> bool:
    try:
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)
        return True
    except Exception:
        return False


def _prune_entries(paths: list[Path], *, keep_count: int, max_age_sec: int, now_s: int) -> int:
    keep = max(0, int(keep_count))
    age_limit = max(86_400, int(max_age_sec))
    ordered = sorted(paths, key=lambda p: _safe_mtime(p, now_s), reverse=True)
    removed = 0
    for idx, p in enumerate(ordered):
        age_sec = max(0, now_s - _safe_mtime(p, now_s))
        if idx < keep and age_sec <= age_limit:
            continue
        if _remove_path(p):
            removed += 1
    return removed


def _cleanup_update_artifacts(
    cfg: AgentConfig,
    *,
    now_s: int | None = None,
    install_dir: Path | None = None,
) -> dict[str, int]:
    now = int(time.time()) if now_s is None else int(now_s)
    install_dir = install_dir or Path("/opt/mcd")
    updates_dir = install_dir / "var" / "updates"
    backup_dir = install_dir / "var" / "backup"

    keep_archives = max(0, int(cfg.mcd_update_keep_archives))
    keep_preupdate = max(0, int(cfg.mcd_update_keep_preupdate_backups))
    max_age_days = max(1, int(cfg.mcd_update_artifacts_max_age_days))
    max_age_sec = max_age_days * 86_400

    removed = {"archives": 0, "preupdate_backups": 0, "stale_dirs": 0}

    if updates_dir.exists():
        archives = [
            p
            for p in updates_dir.iterdir()
            if p.is_file()
            and p.name.startswith("mcd-agent-")
            and (p.name.endswith(".tar.gz") or p.name.endswith(".tgz") or p.name.endswith(".tar"))
        ]
        removed["archives"] = _prune_entries(archives, keep_count=keep_archives, max_age_sec=max_age_sec, now_s=now)

        stale_stage_dirs = [
            p
            for p in updates_dir.iterdir()
            if p.is_dir() and (p.name.startswith("src.next-") or p.name.startswith("src.prev-"))
        ]
        for p in stale_stage_dirs:
            # Keep very fresh staging dirs to avoid racing with non-MCD tooling.
            age_sec = max(0, now - _safe_mtime(p, now))
            if age_sec < 3600:
                continue
            if _remove_path(p):
                removed["stale_dirs"] += 1

    if backup_dir.exists():
        preupdate_backups = [
            p for p in backup_dir.iterdir() if p.is_file() and p.name.startswith("mcd-src-preupdate-") and p.name.endswith(".tgz")
        ]
        removed["preupdate_backups"] = _prune_entries(
            preupdate_backups,
            keep_count=keep_preupdate,
            max_age_sec=max_age_sec,
            now_s=now,
        )

    if any(v > 0 for v in removed.values()):
        logging.info(
            "MCD self-update cleanup: removed archives=%s preupdate_backups=%s stale_dirs=%s",
            removed["archives"],
            removed["preupdate_backups"],
            removed["stale_dirs"],
        )
    return removed


def _maybe_run_update_cleanup(cfg: AgentConfig, state: dict[str, Any], *, now_s: int) -> bool:
    if not bool(cfg.mcd_update_cleanup_enabled):
        return False
    interval_sec = max(300, int(cfg.mcd_update_cleanup_interval_sec or 86_400))
    next_cleanup_ts = int(state.get("next_cleanup_ts", 0) or 0)
    if now_s < next_cleanup_ts:
        return False

    lock_f = _acquire_update_lock(cfg, blocking=False)
    if lock_f is None:
        state["last_cleanup_status"] = "deferred_lock"
        state["next_cleanup_ts"] = now_s + min(300, interval_sec)
        return True
    try:
        removed = _cleanup_update_artifacts(cfg, now_s=now_s)
        state["last_cleanup_ts"] = now_s
        state["last_cleanup_status"] = "ok"
        state["last_cleanup_removed"] = removed
        state["next_cleanup_ts"] = now_s + interval_sec
        return True
    except Exception as e:
        state["last_cleanup_ts"] = now_s
        state["last_cleanup_status"] = f"failed:{e}"
        state["next_cleanup_ts"] = now_s + interval_sec
        logging.warning("MCD self-update cleanup failed: %s", e)
        return True
    finally:
        _release_update_lock(lock_f)


def _cluster_update_enabled(cfg: AgentConfig) -> bool:
    return bool(getattr(cfg, "cluster_id", None)) and _update_policy(cfg) == "cluster" and mysql_state_enabled(cfg)


def _dedupe_hosts(values: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in values:
        text = str(raw or "").strip()
        if not text:
            continue
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(text)
    return out


def _cluster_local_host_name(cfg: AgentConfig) -> str:
    # Prefer the MCC canonical host key for rolling cluster updates. Some older
    # cluster installs did not persist [mcc].host_name locally, but the cache
    # route is ordered by cluster_node_index and uses MCC host keys. Using the
    # local hostname in that case creates duplicate participants such as
    # host-37-... and ananas-xxl for the same node, which deadlocks the rollout.
    try:
        idx = int(getattr(cfg, "cluster_node_index", 0) or 0)
    except Exception:
        idx = 0
    if idx > 0:
        cache_hosts = cluster_route_targets(cfg, "cache")
        if 0 < idx <= len(cache_hosts):
            text = str(cache_hosts[idx - 1] or "").strip()
            if text:
                return text
    ident = resolve_agent_identity(cfg)
    for key in (
        "effective_mcc_host_name",
        "configured_host_name",
        "local_hostname",
        "effective_hostname",
    ):
        text = str(ident.get(key) or "").strip()
        if text:
            return text
    return "unknown-host"


def _cluster_expected_update_hosts(cfg: AgentConfig) -> list[str]:
    hosts: list[str] = []
    # Cache route normally lists all writable web nodes and preserves the operator-defined node order.
    hosts.extend(cluster_route_targets(cfg, "cache"))
    hosts.extend(cluster_route_targets(cfg, "cron"))
    hosts.extend(cluster_route_targets(cfg, "import"))
    # Do not include the backup/replica route in the rolling update quorum.
    # The replica intentionally may run a sqlite/read-only control state mode,
    # so it cannot safely write the Galera-backed update coordinator row.
    hosts.append(_cluster_local_host_name(cfg))
    return _dedupe_hosts(hosts)


def _cluster_sync_host_name(cfg: AgentConfig) -> str:
    cluster_id = str(getattr(cfg, "cluster_id", "") or "").strip() or "default"
    return f"__cluster__:{cluster_id}"


def _cluster_plan_from_decision(cfg: AgentConfig, decision: dict[str, Any], *, now_s: int) -> dict[str, Any] | None:
    status = str(decision.get("status", "")).strip().lower()
    if status not in {"update", "update_available", "up_to_date"}:
        return None
    target = str(decision.get("target", "")).strip()
    package_url = str(decision.get("package_url", "")).strip()
    if not target or not package_url:
        return None
    if target == str(installed_agent_version() or "").strip():
        return None
    return {
        "status": "update",
        "target": target,
        "package_url": package_url,
        "sha256": str(decision.get("sha256", "") or "").strip(),
        "session_id": str(decision.get("session_id", "") or "").strip(),
        "session_owner": _cluster_local_host_name(cfg),
        "created_at": now_s,
    }


def _cluster_local_update_blockers(cfg: AgentConfig) -> list[dict[str, Any]]:
    blockers: list[dict[str, Any]] = []
    if cfg.backup_enabled:
        try:
            if backup_lock_active(cfg):
                blockers.append({"kind": "backup_lock", "message": "backup lock is active"})
        except Exception as e:
            blockers.append({"kind": "backup_lock_probe_failed", "message": str(e)[:300]})
    # Mautic/PHP workers are external work and intentionally do not block the
    # MCD rollout. The source/update lock acquired by apply_update() is the
    # barrier for MCD-owned deployment/migration operations; backup has its
    # own lock above. Keep this list limited to those explicit MCD gates.
    return blockers


def _defer_update_for_backup_lock(
    cfg: AgentConfig,
    state: dict[str, Any],
    *,
    target: str,
    session_id: str,
    now_s: int,
) -> str | None:
    """Fail closed before an update can restart MCD during a backup.

    The automatic updater already checks this lock, but explicit CLI apply used
    to bypass that check and could restart the service while a cluster offsite
    dump still owned a prepared read-only mysqld. Keep the same safety rule for
    every update path, including source/package mismatch restarts.
    """
    if not bool(getattr(cfg, "backup_enabled", False)):
        return None
    try:
        locked = backup_lock_active(cfg)
    except Exception as e:
        msg = f"MCD update deferred: backup state cannot be verified ({str(e)[:300]})"
        status = "deferred_backup_probe"
    else:
        if not locked:
            return None
        msg = "MCD update deferred: backup lock is active"
        status = "deferred_backup_lock"
    state.update(
        {
            "last_status": status,
            "last_result": msg,
            "last_target": target,
            "last_attempt_ts": now_s,
            "last_session_id": session_id,
        }
    )
    _write_state(cfg, state)
    if session_id:
        release_session(
            cfg,
            session_id,
            result_status="deferred",
            result_message=msg,
            new_version=installed_agent_version(),
        )
    return msg


def _cluster_payload_plan(payload: dict[str, Any]) -> dict[str, Any] | None:
    plan = payload.get("plan")
    if not isinstance(plan, dict):
        return None
    target = str(plan.get("target", "") or "").strip()
    package_url = str(plan.get("package_url", "") or "").strip()
    if not target or not package_url:
        return None
    out = dict(plan)
    out["status"] = "update"
    return out


def _cluster_update_lock_expired(lock: Any, *, now_s: int, ttl_sec: int) -> bool:
    if not isinstance(lock, dict):
        return True
    ts = float(lock.get("ts") or 0.0)
    if ts <= 0:
        return True
    return (now_s - ts) > max(60, int(ttl_sec))


def _cluster_update_mutate(cfg: AgentConfig, mutator: Any) -> Any:
    names = mysql_state_table_names(cfg)
    table = names["runtime_sync"]
    host_name = _cluster_sync_host_name(cfg)
    key = _CLUSTER_UPDATE_SYNC_KEY
    now_s = int(time.time())
    conn = mysql_state_connection(cfg)
    try:
        conn.begin()
        with conn.cursor() as cur:
            cur.execute(
                f"""
                INSERT INTO `{table}`(host_name, `key`, payload_json, updated_at)
                VALUES(%s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE updated_at=updated_at
                """,
                (host_name, key, "{}", now_s),
            )
            cur.execute(
                f"""
                SELECT payload_json
                FROM `{table}`
                WHERE host_name=%s AND `key`=%s
                FOR UPDATE
                """,
                (host_name, key),
            )
            row = cur.fetchone() or {}
            raw_payload = row.get("payload_json") if isinstance(row, dict) else None
            try:
                payload = json.loads(str(raw_payload or "{}"))
            except Exception:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            result = mutator(payload)
            payload["updated_at"] = now_s
            cur.execute(
                f"""
                UPDATE `{table}`
                SET payload_json=%s, updated_at=%s
                WHERE host_name=%s AND `key`=%s
                """,
                (json.dumps(payload, ensure_ascii=True, separators=(",", ":")), now_s, host_name, key),
            )
        conn.commit()
        return result
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _cluster_update_seed_or_refresh(
    cfg: AgentConfig,
    payload: dict[str, Any],
    *,
    candidate_plan: dict[str, Any] | None,
    expected_hosts: list[str],
    local_host: str,
    blockers: list[dict[str, Any]],
    now_s: int,
) -> dict[str, Any] | None:
    current_plan = _cluster_payload_plan(payload)
    if candidate_plan is not None:
        current_target = str((current_plan or {}).get("target", "") or "").strip()
        candidate_target = str(candidate_plan.get("target", "") or "").strip()
        phase = str(payload.get("phase", "") or "").strip().lower()
        if (
            not current_plan
            or phase in {"", "done", "failed"}
            or _artifact_identity(candidate_plan) != _artifact_identity(current_plan)
        ):
            payload.clear()
            payload.update(
                {
                    "cluster_id": str(getattr(cfg, "cluster_id", "") or ""),
                    "phase": "download",
                    "plan": dict(candidate_plan),
                    "expected_hosts": expected_hosts,
                    "nodes": {},
                    "created_at": now_s,
                }
            )
            current_plan = dict(candidate_plan)
        elif candidate_target == current_target:
            # Preserve the first session owner, but refresh immutable package metadata if MCC changed it.
            plan = dict(current_plan)
            for field in ("package_url", "sha256"):
                if str(candidate_plan.get(field, "") or "").strip():
                    plan[field] = str(candidate_plan.get(field) or "").strip()
            payload["plan"] = plan
            current_plan = plan
    else:
        phase = str(payload.get("phase", "") or "").strip().lower()
        if current_plan and phase in {"done", "failed"}:
            return None

    if not current_plan:
        return None

    payload["expected_hosts"] = _dedupe_hosts(list(payload.get("expected_hosts") or []) + expected_hosts)
    nodes = payload.setdefault("nodes", {})
    if not isinstance(nodes, dict):
        nodes = {}
        payload["nodes"] = nodes
    for host in payload["expected_hosts"]:
        node = nodes.setdefault(host, {})
        if not isinstance(node, dict):
            node = {}
            nodes[host] = node
        node.setdefault("download_status", "pending")
        node.setdefault("install_status", "pending")
    local_node = nodes.setdefault(local_host, {})
    local_node.update(
        {
            "last_seen": now_s,
            "running_version": __version__,
            "node_index": int(getattr(cfg, "cluster_node_index", 0) or 0),
            "node_role": str(getattr(cfg, "cluster_node_role", "") or ""),
            "blockers": blockers,
            "blockers_at": now_s,
        }
    )
    target = str((current_plan or {}).get("target", "") or "").strip()
    if target and str(installed_agent_version() or "").strip() == target:
        local_node["download_status"] = "downloaded"
        local_node["install_status"] = "success"
        local_node.setdefault("downloaded_at", now_s)
        local_node.setdefault("installed_at", now_s)
    return current_plan


def _cluster_recent_blockers(payload: dict[str, Any], *, now_s: int) -> list[str]:
    blockers: list[str] = []
    nodes = payload.get("nodes")
    if not isinstance(nodes, dict):
        return ["cluster update state has no node health"]
    for host in payload.get("expected_hosts") or []:
        node = nodes.get(host)
        if not isinstance(node, dict):
            blockers.append(f"{host}: no update health")
            continue
        if str(node.get("install_status") or "") == "success":
            continue
        seen = int(node.get("last_seen") or 0)
        if seen <= 0 or now_s - seen > _CLUSTER_UPDATE_HEALTH_STALE_SEC:
            blockers.append(f"{host}: update health stale")
            continue
        raw_blockers = node.get("blockers")
        if isinstance(raw_blockers, list) and raw_blockers:
            label = str(raw_blockers[0].get("kind") if isinstance(raw_blockers[0], dict) else raw_blockers[0])
            blockers.append(f"{host}: {label}")
    return blockers


def _all_cluster_hosts_have_status(payload: dict[str, Any], field: str, value: str) -> bool:
    nodes = payload.get("nodes")
    if not isinstance(nodes, dict):
        return False
    for host in payload.get("expected_hosts") or []:
        node = nodes.get(host)
        if not isinstance(node, dict) or str(node.get(field) or "") != value:
            return False
    return True


def _next_cluster_host_for_status(payload: dict[str, Any], field: str, value: str) -> str | None:
    nodes = payload.get("nodes")
    if not isinstance(nodes, dict):
        return None
    for host in payload.get("expected_hosts") or []:
        node = nodes.get(host)
        if not isinstance(node, dict) or str(node.get(field) or "") != value:
            return str(host)
    return None


def _cluster_update_decide_locked(
    cfg: AgentConfig,
    payload: dict[str, Any],
    *,
    candidate_plan: dict[str, Any] | None,
    now_s: int,
) -> dict[str, Any]:
    local_host = _cluster_local_host_name(cfg)
    expected_hosts = _cluster_expected_update_hosts(cfg)
    blockers = _cluster_local_update_blockers(cfg)
    plan = _cluster_update_seed_or_refresh(
        cfg,
        payload,
        candidate_plan=candidate_plan,
        expected_hosts=expected_hosts,
        local_host=local_host,
        blockers=blockers,
        now_s=now_s,
    )
    if plan is None:
        return {"action": "idle", "handled": False}

    phase = str(payload.get("phase", "download") or "download").strip().lower()
    nodes = payload.get("nodes") if isinstance(payload.get("nodes"), dict) else {}
    local_node = nodes.get(local_host) if isinstance(nodes, dict) else {}
    if not isinstance(local_node, dict):
        local_node = {}
        nodes[local_host] = local_node

    if phase == "download":
        if _all_cluster_hosts_have_status(payload, "download_status", "downloaded"):
            payload["phase"] = "install"
            phase = "install"
        else:
            next_host = _next_cluster_host_for_status(payload, "download_status", "downloaded")
            lock = payload.get("download_lock")
            if _cluster_update_lock_expired(lock, now_s=now_s, ttl_sec=_CLUSTER_UPDATE_DOWNLOAD_LOCK_TTL_SEC):
                payload.pop("download_lock", None)
                lock = None
            if str(local_node.get("download_status") or "") == "downloaded":
                return {"action": "wait", "handled": True, "message": "cluster update: package downloaded locally; waiting for peers"}
            if next_host != local_host:
                return {
                    "action": "wait",
                    "handled": True,
                    "message": f"cluster update: waiting for {next_host or 'peer'} package download",
                }
            if isinstance(lock, dict) and str(lock.get("host") or "") != local_host:
                return {
                    "action": "wait",
                    "handled": True,
                    "message": f"cluster update: package download held by {lock.get('host')}",
                }
            payload["download_lock"] = {
                "host": local_host,
                "node_index": int(getattr(cfg, "cluster_node_index", 0) or 0),
                "ts": now_s,
            }
            local_node["download_status"] = "running"
            local_node["download_started_at"] = now_s
            return {"action": "download", "handled": True, "plan": dict(plan), "local_host": local_host}

    if phase == "install":
        if not _all_cluster_hosts_have_status(payload, "download_status", "downloaded"):
            payload["phase"] = "download"
            return {"action": "wait", "handled": True, "message": "cluster update: waiting for all packages to be downloaded"}
        if _all_cluster_hosts_have_status(payload, "install_status", "success"):
            payload["phase"] = "done"
            payload["completed_at"] = now_s
            return {"action": "done", "handled": True, "message": "cluster update: completed"}
        recent_blockers = _cluster_recent_blockers(payload, now_s=now_s)
        if recent_blockers:
            return {
                "action": "wait",
                "handled": True,
                "message": "cluster update deferred: " + "; ".join(recent_blockers[:5]),
            }
        next_host = _next_cluster_host_for_status(payload, "install_status", "success")
        if next_host != local_host:
            return {
                "action": "wait",
                "handled": True,
                "message": f"cluster update: waiting for {next_host or 'peer'} install",
            }
        lock = payload.get("install_lock")
        if _cluster_update_lock_expired(lock, now_s=now_s, ttl_sec=_CLUSTER_UPDATE_INSTALL_LOCK_TTL_SEC):
            payload.pop("install_lock", None)
            lock = None
        if isinstance(lock, dict) and str(lock.get("host") or "") != local_host:
            return {
                "action": "wait",
                "handled": True,
                "message": f"cluster update: install held by {lock.get('host')}",
            }
        payload["install_lock"] = {
            "host": local_host,
            "node_index": int(getattr(cfg, "cluster_node_index", 0) or 0),
            "ts": now_s,
        }
        local_node["install_status"] = "running"
        local_node["install_started_at"] = now_s
        return {"action": "install", "handled": True, "plan": dict(plan), "local_host": local_host}

    if phase == "failed":
        return {
            "action": "failed",
            "handled": True,
            "message": f"cluster update failed on {payload.get('failed_host') or 'unknown node'}: {payload.get('failed_reason') or '-'}",
        }
    return {"action": "done", "handled": True, "message": "cluster update: no active action"}


def _cluster_update_finalize_download(
    cfg: AgentConfig,
    *,
    local_host: str,
    ok: bool,
    message: str,
    now_s: int,
) -> None:
    def mutator(payload: dict[str, Any]) -> None:
        nodes = payload.setdefault("nodes", {})
        node = nodes.setdefault(local_host, {}) if isinstance(nodes, dict) else {}
        if isinstance(node, dict):
            node["download_status"] = "downloaded" if ok else "failed"
            node["download_result"] = message[:500]
            node["download_finished_at"] = now_s
        lock = payload.get("download_lock")
        if isinstance(lock, dict) and str(lock.get("host") or "") == local_host:
            payload.pop("download_lock", None)
        if ok and _all_cluster_hosts_have_status(payload, "download_status", "downloaded"):
            payload["phase"] = "install"

    _cluster_update_mutate(cfg, mutator)


def _cluster_update_finalize_install(
    cfg: AgentConfig,
    *,
    local_host: str,
    ok: bool,
    message: str,
    now_s: int,
) -> None:
    def mutator(payload: dict[str, Any]) -> None:
        nodes = payload.setdefault("nodes", {})
        node = nodes.setdefault(local_host, {}) if isinstance(nodes, dict) else {}
        if isinstance(node, dict):
            node["install_status"] = "success" if ok else "failed"
            node["install_result"] = message[:500]
            node["install_finished_at"] = now_s
            node["running_version"] = str(payload.get("plan", {}).get("target") or __version__) if ok else __version__
        lock = payload.get("install_lock")
        if isinstance(lock, dict) and str(lock.get("host") or "") == local_host:
            payload.pop("install_lock", None)
        if ok and _all_cluster_hosts_have_status(payload, "install_status", "success"):
            payload["phase"] = "done"
            payload["completed_at"] = now_s
        if not ok:
            payload["phase"] = "failed"
            payload["failed_host"] = local_host
            payload["failed_reason"] = message[:500]

    _cluster_update_mutate(cfg, mutator)


def maybe_cluster_auto_update(
    cfg: AgentConfig,
    decision: dict[str, Any],
    *,
    now_s: int,
) -> tuple[bool, str | None, int]:
    if not _cluster_update_enabled(cfg):
        return False, None, 0
    candidate_plan = _cluster_plan_from_decision(cfg, decision, now_s=now_s)
    retry_sec = max(60, int(getattr(cfg, "mcd_update_wait_retry_sec", 60) or 60))

    try:
        action = _cluster_update_mutate(
            cfg,
            lambda payload: _cluster_update_decide_locked(
                cfg,
                payload,
                candidate_plan=candidate_plan,
                now_s=now_s,
            ),
        )
    except Exception as e:
        logging.warning("MCD cluster update coordinator unavailable: %s", e)
        return False, None, 0

    if not isinstance(action, dict) or not bool(action.get("handled")):
        return False, None, 0

    action_name = str(action.get("action") or "wait")
    if action_name == "download":
        plan = action.get("plan") if isinstance(action.get("plan"), dict) else {}
        local_host = str(action.get("local_host") or _cluster_local_host_name(cfg))
        try:
            archive_path = _ensure_update_archive(cfg, plan)
            msg = f"cluster update: package downloaded on {local_host}: {archive_path}"
            _cluster_update_finalize_download(cfg, local_host=local_host, ok=True, message=msg, now_s=int(time.time()))
            return True, msg, retry_sec
        except Exception as e:
            msg = f"cluster update download failed on {local_host}: {e}"
            _cluster_update_finalize_download(cfg, local_host=local_host, ok=False, message=msg, now_s=int(time.time()))
            return True, msg, retry_sec

    if action_name == "install":
        plan = dict(action.get("plan") if isinstance(action.get("plan"), dict) else {})
        local_host = str(action.get("local_host") or _cluster_local_host_name(cfg))
        if str(plan.get("session_owner") or "") != local_host:
            plan["session_id"] = ""
        ok, msg = apply_update(cfg, plan)
        _cluster_update_finalize_install(cfg, local_host=local_host, ok=ok, message=msg, now_s=int(time.time()))
        return True, msg, retry_sec

    msg = str(action.get("message") or "cluster update: waiting")
    return True, msg, retry_sec


def apply_update(cfg: AgentConfig, plan: dict[str, Any]) -> tuple[bool, str]:
    if blocker := _legacy_update_blocker(cfg):
        return False, blocker
    assert_production_runtime_origin(getattr(cfg, "mcd_install_dir", "/opt/mcd"))
    # Use the existing source-update lock for the entire mutation path,
    # including package-sync repairs and restart-only updates. Operations
    # retain a shared lease even while no PHP console process is present.
    if str(plan.get("status", "")).strip().lower() not in {"update", "update_available"} or not plan.get("target") or not plan.get("package_url"):
        return _apply_update_locked(cfg, plan, None)
    lock_f = _acquire_update_lock(cfg, blocking=False)
    if lock_f is None:
        message = "MCD update deferred: source operation or another update is active"
        state = _read_state(cfg)
        session_id = str(plan.get("session_id", "")).strip()
        state.update(last_status="deferred_source_operation", last_result=message,
                     last_target=str(plan["target"]), last_attempt_ts=int(time.time()),
                     last_session_id=session_id)
        _write_state(cfg, state)
        if session_id:
            release_session(cfg, session_id, result_status="deferred",
                            result_message=message, new_version=installed_agent_version())
        return False, message
    try:
        return _apply_update_locked(cfg, plan, lock_f)
    finally:
        _release_update_lock(lock_f)


def _apply_update_locked(cfg: AgentConfig, plan: dict[str, Any], lock_f) -> tuple[bool, str]:
    status = str(plan.get("status", "")).strip().lower()
    if status == "update_available":
        # MCC may return update_available when the host should download/apply
        # without holding a central update session (notably cluster-channel
        # coordination). Treat that as an executable plan once target and
        # package_url are present.
        status = "update"
    if status != "update":
        return False, f"no update plan (status={status or '-'})"
    target = str(plan.get("target", "")).strip()
    package_url = str(plan.get("package_url", "")).strip()
    if not target or not package_url:
        return False, "invalid plan: target/package_url is required"
    state = _read_state(cfg)
    session_id = str(plan.get("session_id", "")).strip()
    now_s = int(time.time())
    backup_defer = _defer_update_for_backup_lock(
        cfg,
        state,
        target=target,
        session_id=session_id,
        now_s=now_s,
    )
    if backup_defer is not None:
        return False, backup_defer
    refreshed_plan, revalidation_error = _revalidate_channel_plan(cfg, plan)
    if revalidation_error is not None or refreshed_plan is None:
        msg = revalidation_error or "MCD update rejected: channel revalidation failed"
        state.update(
            {
                "last_status": "channel_revalidation_failed",
                "last_result": msg,
                "last_target": target,
                "last_attempt_ts": now_s,
                "last_session_id": session_id,
            }
        )
        _write_state(cfg, state)
        if session_id:
            release_session(
                cfg,
                session_id,
                result_status="deferred",
                result_message=msg,
                new_version=installed_agent_version(),
            )
        return False, msg
    plan = refreshed_plan
    target = str(plan.get("target", "")).strip()
    package_url = str(plan.get("package_url", "")).strip()
    session_id = str(plan.get("session_id", "")).strip()
    # Do not inspect or gate on live Mautic/PHP console PIDs here. Their
    # supervisor-owned process identity survives the restart and TaskStore
    # re-adopts the work. Only MCD-owned locks/barriers may defer this path:
    # backup_lock_active above and the exclusive source/update lease acquired
    # by apply_update().
    install_dir = Path(str(getattr(cfg, "mcd_install_dir", "/opt/mcd") or "/opt/mcd"))
    profile_authority = capture_profile_authority(
        str(getattr(cfg, "config_file_path", "") or ""),
        str(install_dir),
    )
    src_dir = install_dir / "runtime"
    current_installed = installed_agent_version()
    if target == str(current_installed or "").strip():
        if current_installed != __version__ or _agent_package_sync_needed(current_installed):
            repair_note = ""
            if _agent_package_sync_needed(current_installed):
                repair_note = "; " + _repair_agent_package_sync(install_dir, src_dir)
            restore_profile_authority(profile_authority)
            msg = (
                f"source/running version mismatch repaired: source={current_installed} "
                f"running={__version__}{repair_note}; service restart scheduled"
            )
            state.update(
                {
                    "last_status": "version_mismatch_restart",
                    "last_result": msg,
                    "last_target": target,
                    "last_attempt_ts": now_s,
                    "last_session_id": session_id,
                }
            )
            _clear_active_campaign_process_state(state)
            _write_state(cfg, state)
            if session_id:
                release_session(
                    cfg,
                    session_id,
                    result_status="success",
                    result_message=msg,
                    new_version=current_installed,
                )
            _restart_service_async()
            return True, msg
        if session_id:
            release_session(
                cfg,
                session_id,
                result_status="success",
                result_message=f"already up-to-date ({current_installed})",
                new_version=current_installed,
            )
        return False, f"already up-to-date ({current_installed})"

    backup_dir = install_dir / "var" / "backup"
    updates_dir = install_dir / "var" / "updates"
    src_next_dir = updates_dir / f"runtime.next-{target}"
    backup_dir.mkdir(parents=True, exist_ok=True)
    updates_dir.mkdir(parents=True, exist_ok=True)

    archive_path = _update_archive_path(target)
    backup_path = backup_dir / f"mcd-runtime-preupdate-{now_s}.tgz"

    old_src_dir: Path | None = None
    swapped = False
    forbidden_legacy = install_dir / "src"
    retired_forbidden: Path | None = None
    try:
        archive_path = _ensure_update_archive(cfg, plan)

        if src_dir.exists():
            with tarfile.open(backup_path, "w:gz") as tf:
                tf.add(src_dir, arcname="runtime")

        if src_next_dir.exists():
            shutil.rmtree(src_next_dir)
        _extract_archive_to_dir(archive_path, src_next_dir)
        _install_requirements_for_staged_source(install_dir, src_next_dir)
        _pre_switch_smoke_check(install_dir, src_next_dir)
        _preserve_runtime_cache(src_dir, src_next_dir)

        old_src_dir = updates_dir / f"runtime.prev-{now_s}"
        if old_src_dir.exists():
            shutil.rmtree(old_src_dir)
        if src_dir.exists():
            os.replace(src_dir, old_src_dir)
        os.replace(src_next_dir, src_dir)
        swapped = True
        _install_agent_package_for_source(install_dir, src_dir)
        restore_profile_authority(profile_authority)
        _ensure_mcd_service_kill_mode()
        _migrate_forbidden_runtime_includes(
            str(getattr(cfg, "config_file_path", "") or ""),
            install_dir,
            src_dir,
        )
        if forbidden_legacy.exists() or forbidden_legacy.is_symlink():
            retired_forbidden = updates_dir / f"forbidden-src.retired-{now_s}-{time.time_ns()}"
            os.replace(forbidden_legacy, retired_forbidden)
        release_session(
            cfg,
            session_id,
            result_status="success",
            result_message=f"updated to {target}",
            new_version=target,
        )
        state.update(
            {
                "last_status": "success",
                "last_result": f"updated to {target}",
                "last_target": target,
                "last_attempt_ts": now_s,
                "last_session_id": session_id,
            }
        )
        _clear_active_campaign_process_state(state)
        if _cluster_update_enabled(cfg):
            local_host = _cluster_local_host_name(cfg)
            state["last_cluster_update_result"] = f"update applied -> {target}; runtime package activated, service restart scheduled"
            try:
                _cluster_update_finalize_download(
                    cfg,
                    local_host=local_host,
                    ok=True,
                    message=f"cluster update: package downloaded on {local_host}: {archive_path}",
                    now_s=now_s,
                )
                _cluster_update_finalize_install(
                    cfg,
                    local_host=local_host,
                    ok=True,
                    message=f"updated to {target}",
                    now_s=now_s,
                )
            except Exception as ce:
                logging.warning("cluster update coordinator finalize after local apply failed: %s", ce)
        if bool(cfg.mcd_update_cleanup_enabled):
            try:
                state["last_cleanup_removed"] = _cleanup_update_artifacts(cfg, now_s=now_s)
                state["last_cleanup_ts"] = now_s
                state["last_cleanup_status"] = "ok"
                state["next_cleanup_ts"] = now_s + max(300, int(cfg.mcd_update_cleanup_interval_sec or 86_400))
            except Exception as ce:
                state["last_cleanup_status"] = f"failed:{ce}"
        _write_state(cfg, state)
        try:
            if old_src_dir is not None and old_src_dir.exists():
                shutil.rmtree(old_src_dir)
        except Exception:
            pass
        _restart_service_async()
        # No failing activation step remains. The forbidden production tree
        # has already left its production path atomically; final cleanup is
        # best-effort and never turns a committed update into a rollback.
        if retired_forbidden is not None and (retired_forbidden.exists() or retired_forbidden.is_symlink()):
            try:
                if retired_forbidden.is_symlink() or not retired_forbidden.is_dir():
                    retired_forbidden.unlink(missing_ok=True)
                else:
                    shutil.rmtree(retired_forbidden)
            except OSError as cleanup_exc:
                logging.warning("forbidden production tree cleanup deferred: %s", cleanup_exc)
        return True, f"update applied -> {target}; runtime package activated, service restart scheduled"
    except Exception as e:
        msg = str(e)
        # Best-effort rollback from the previous verified runtime artifact.
        rollback_errors: list[str] = []
        try:
            if retired_forbidden is not None and (retired_forbidden.exists() or retired_forbidden.is_symlink()):
                if forbidden_legacy.exists() or forbidden_legacy.is_symlink():
                    raise RuntimeError("cannot restore forbidden production tree: destination exists")
                os.replace(retired_forbidden, forbidden_legacy)
            if swapped and old_src_dir is not None and old_src_dir.exists():
                if src_dir.exists():
                    shutil.rmtree(src_dir)
                os.replace(old_src_dir, src_dir)
            elif backup_path.exists():
                if src_dir.exists():
                    shutil.rmtree(src_dir)
                with tarfile.open(backup_path, "r:gz") as tf:
                    tf.extractall(install_dir)
            if src_dir.exists():
                _install_agent_package_for_source(install_dir, src_dir)
            restore_profile_authority(profile_authority)
        except Exception as rollback_exc:
            rollback_errors.append(str(rollback_exc))
        try:
            if src_next_dir.exists():
                shutil.rmtree(src_next_dir)
        except Exception:
            pass
        if rollback_errors:
            msg = f"{msg}; rollback failed: {'; '.join(rollback_errors)[:500]}"
        release_session(
            cfg,
            session_id,
            result_status="failed",
            result_message=msg,
            new_version=installed_agent_version(),
        )
        state.update(
            {
                "last_status": "failed",
                "last_result": msg,
                "last_target": target,
                "last_attempt_ts": now_s,
                "last_session_id": session_id,
            }
        )
        if bool(cfg.mcd_update_cleanup_enabled):
            try:
                state["last_cleanup_removed"] = _cleanup_update_artifacts(cfg, now_s=now_s)
                state["last_cleanup_ts"] = now_s
                state["last_cleanup_status"] = "ok"
                state["next_cleanup_ts"] = now_s + max(300, int(cfg.mcd_update_cleanup_interval_sec or 86_400))
            except Exception as ce:
                state["last_cleanup_status"] = f"failed:{ce}"
        _write_state(cfg, state)
        return False, msg
    finally:
        _release_update_lock(lock_f)


def maybe_auto_update(cfg: AgentConfig, *, force: bool = False) -> tuple[str | None, int]:
    if blocker := _legacy_update_blocker(cfg):
        return blocker, 0
    state = _read_state(cfg)
    now_s = int(time.time())
    cleanup_state_changed = _maybe_run_update_cleanup(cfg, state, now_s=now_s)
    auto = bool(cfg.mcd_auto_update_enabled) and _update_policy(cfg) != "off"
    cluster_update_mode = auto and _cluster_update_enabled(cfg)
    barrier_recovery: dict[str, Any] = {}
    # Recover an orphaned updater barrier even while MCC polling is inside its
    # normal backoff window. A backup lock remains authoritative and therefore
    # suppresses recovery until that critical operation ends.
    barrier_recovery_allowed = True
    if cfg.backup_enabled and not cluster_update_mode:
        try:
            barrier_recovery_allowed = not backup_lock_active(cfg)
        except Exception as e:
            barrier_recovery_allowed = False
            logging.warning("MCD update admission recovery backup-lock check failed: %s", e)
    if barrier_recovery_allowed:
        try:
            barrier_recovery = recover_stale_update_admission_barrier(cfg)
            if barrier_recovery.get("recovered"):
                state["last_barrier_recovery"] = barrier_recovery.get("reason", "recovered")
                state["last_barrier_recovery_ts"] = now_s
                cleanup_state_changed = True
        except Exception as e:
            # Recovery is deliberately conservative: an observation failure
            # must leave the barrier in place and never turn into a bypass.
            logging.warning("MCD update admission recovery failed: %s", e)
    next_allowed = int(state.get("next_check_ts", 0) or 0)
    if not force and now_s < next_allowed:
        # A cluster rollout is coordinated through the shared Galera state and
        # can be advanced by another node while this node's local MCC check is
        # still sleeping. Keep reconciling active shared plans so nodes that are
        # already on the target version mark themselves done immediately, and
        # peers do not wait up to the full MCC check interval.
        if cluster_update_mode:
            try:
                handled, cluster_msg, cluster_retry = maybe_cluster_auto_update(cfg, {}, now_s=now_s)
            except Exception as e:
                logging.warning("MCD cluster update coordinator unavailable during reconcile: %s", e)
                handled, cluster_msg, cluster_retry = False, None, 0
            if handled:
                state2 = _read_state(cfg)
                state2["last_cluster_update_result"] = cluster_msg or ""
                state2["next_check_ts"] = now_s + max(60, int(cluster_retry or cfg.mcd_update_wait_retry_sec or 60))
                if cleanup_state_changed:
                    state2["last_cleanup_ts"] = state.get("last_cleanup_ts")
                    state2["last_cleanup_status"] = state.get("last_cleanup_status")
                    state2["last_cleanup_removed"] = state.get("last_cleanup_removed")
                    state2["next_cleanup_ts"] = state.get("next_cleanup_ts")
                _write_state(cfg, state2)
                return cluster_msg, int(state2["next_check_ts"]) - now_s
        if cleanup_state_changed:
            _write_state(cfg, state)
        return None, max(1, next_allowed - now_s)

    if cfg.backup_enabled and not cluster_update_mode:
        try:
            if backup_lock_active(cfg):
                retry_sec = max(5, int(cfg.poll_interval_sec or 10))
                state["last_check_ts"] = now_s
                state["last_check_status"] = "deferred_backup_lock"
                state["next_check_ts"] = now_s + retry_sec
                _write_state(cfg, state)
                return "MCD update deferred: backup lock is active", retry_sec
        except Exception as e:
            logging.warning("MCD update backup lock check failed: %s", e)

    active_mautic = _active_mautic_processes()
    if active_mautic:
        state["active_mautic_processes"] = active_mautic[:10]
    else:
        state.pop("active_mautic_processes", None)

    # Cluster mode has its own Galera-backed rollout coordinator, so MCC is
    # queried as a release catalog and must not reserve a per-host update slot.
    decision = check_with_mcc(cfg, auto_update_enabled=(auto and not cluster_update_mode))
    status = str(decision.get("status", "")).strip().lower()
    # A downstream admission gate must not strand an older MCD runtime. MCC
    # may return the ordinary signed MCD package plan together with this
    # explicit reason; auto-update may repair MCD first and then let the normal
    # downstream admission resume. Incomplete or non-newer plans stay disabled.
    admission_reason = str(decision.get("reason", "")).strip().lower()
    if admission_reason == "mcc_update_admission_disabled" and auto:
        target = str(decision.get("target", "")).strip()
        package_url = str(decision.get("package_url", "")).strip()
        if target and package_url and _decision_requires_sync(decision, installed_agent_version()):
            decision = dict(decision)
            decision["status"] = "update"
            decision["mcd_update_admission_override"] = "stale_mcd_runtime_repair"
            status = "update"
    # MCC may correctly return ``up_to_date`` for a channel whose published
    # artifact is numerically older than the runtime.  Channel ownership is
    # authoritative: an assigned 1.6 artifact must not be skipped merely
    # because a 1.7 runtime was previously admitted.
    if status == "up_to_date" and _decision_requires_sync(decision, installed_agent_version()):
        decision = dict(decision)
        decision["status"] = "update"
        decision["channel_sync_required"] = True
        status = "update"
    retry_after = int(decision.get("retry_after_sec", 0) or 0)
    if retry_after <= 0:
        retry_after = int(cfg.mcd_update_check_interval_sec or 3600)

    state["last_check_ts"] = now_s
    state["last_check_status"] = status or "unknown"
    state["last_decision"] = decision

    update_barrier = False
    pause_flag = scheduler_pause_path(cfg)

    def release_update_barrier() -> None:
        nonlocal update_barrier
        if not update_barrier:
            return
        try:
            remove_update_admission_barrier(cfg)
        except OSError:
            logging.warning("MCD update admission barrier cleanup failed: %s", pause_flag)
        finally:
            update_barrier = False

    if status in {"update", "update_available"} and bool(decision.get("target")):
        # Acquire the same admission lock used by the daemon's final submit
        # boundary before publishing the barrier. Once this returns, no new
        # task can pass the final check and spawn after the barrier timestamp.
        with scheduler_admission_lock(cfg):
            if not pause_flag.exists():
                create_update_admission_barrier(cfg, target=str(decision.get("target") or ""))
                update_barrier = True

    if cluster_update_mode:
        handled, cluster_msg, cluster_retry = maybe_cluster_auto_update(cfg, decision, now_s=now_s)
        if handled:
            release_update_barrier()
            state2 = _read_state(cfg)
            state2["last_check_ts"] = now_s
            state2["last_check_status"] = status or "unknown"
            state2["last_decision"] = decision
            state2["last_cluster_update_result"] = cluster_msg or ""
            state2["next_check_ts"] = now_s + max(60, int(cluster_retry or cfg.mcd_update_wait_retry_sec or 60))
            _write_state(cfg, state2)
            return cluster_msg, int(state2["next_check_ts"]) - now_s
        if status in {"update", "update_available"}:
            release_update_barrier()
            retry_sec = max(60, int(cfg.mcd_update_wait_retry_sec or retry_after or 60))
            msg = "MCD cluster update deferred: shared cluster coordinator is unavailable"
            state["last_cluster_update_result"] = msg
            state["next_check_ts"] = now_s + retry_sec
            _write_state(cfg, state)
            return msg, retry_sec

    if status in {"up_to_date", "disabled"}:
        current_installed = installed_agent_version()
        if current_installed != __version__ or _agent_package_sync_needed(current_installed):
            install_dir = Path(str(getattr(cfg, "mcd_install_dir", "/opt/mcd") or "/opt/mcd"))
            repair_note = ""
            if _agent_package_sync_needed(current_installed):
                repair_note = "; " + _repair_agent_package_sync(install_dir, install_dir / "runtime")
            _restart_service_async()
            state["last_status"] = "version_mismatch_restart"
            state["last_result"] = (
                f"source/running version mismatch repaired: source={current_installed} "
                f"running={__version__}{repair_note}; service restart scheduled"
            )
            _clear_active_campaign_process_state(state)
            state["next_check_ts"] = now_s + max(60, int(cfg.mcd_update_wait_retry_sec or 60))
            _write_state(cfg, state)
            return str(state["last_result"]), int(state["next_check_ts"]) - now_s
        state["next_check_ts"] = now_s + max(60, int(cfg.mcd_update_check_interval_sec))
        _clear_active_campaign_process_state(state)
        _write_state(cfg, state)
        return None, int(state["next_check_ts"]) - now_s

    if status == "wait":
        state["next_check_ts"] = now_s + max(60, int(cfg.mcd_update_wait_retry_sec or retry_after))
        _write_state(cfg, state)
        return "MCD update: MCC slots busy, waiting for next retry", int(state["next_check_ts"]) - now_s

    if status in {"update", "update_available"}:
        target = str(decision.get("target", "")).strip()
        current_installed = installed_agent_version()
        if target == str(current_installed or "").strip():
            if current_installed != __version__ or _agent_package_sync_needed(current_installed):
                install_dir = Path(str(getattr(cfg, "mcd_install_dir", "/opt/mcd") or "/opt/mcd"))
                repair_note = ""
                if _agent_package_sync_needed(current_installed):
                    repair_note = "; " + _repair_agent_package_sync(install_dir, install_dir / "runtime")
                _restart_service_async()
                state["last_status"] = "version_mismatch_restart"
                state["last_result"] = (
                    f"source/running version mismatch repaired: source={current_installed} "
                    f"running={__version__}{repair_note}; service restart scheduled"
                )
                _clear_active_campaign_process_state(state)
                release_update_barrier()
                state["next_check_ts"] = now_s + max(60, int(cfg.mcd_update_wait_retry_sec or 60))
                _write_state(cfg, state)
                return str(state["last_result"]), int(state["next_check_ts"]) - now_s
            state["next_check_ts"] = now_s + max(60, int(cfg.mcd_update_check_interval_sec))
            _clear_active_campaign_process_state(state)
            release_update_barrier()
            _write_state(cfg, state)
            return None, int(state["next_check_ts"]) - now_s
        if status == "update_available" and not auto:
            release_update_barrier()
            state["next_check_ts"] = now_s + max(60, int(cfg.mcd_update_check_interval_sec))
            _write_state(cfg, state)
            return f"MCD update available: current={current_installed} target={target}", int(state["next_check_ts"]) - now_s
        try:
            ok, msg = apply_update(cfg, decision)
        finally:
            # A failed or interrupted source operation must not leave a
            # scheduler-wide MCD barrier behind. The source-operation lock and
            # owner metadata make the recovery path safe across a crash.
            release_update_barrier()
        # apply_update() persists result fields (last_status/last_result/...).
        # Re-read to avoid overwriting them with stale pre-apply state.
        state2 = _read_state(cfg)
        state2["last_check_ts"] = now_s
        state2["last_check_status"] = status or "unknown"
        state2["last_decision"] = decision
        state2["next_check_ts"] = now_s + max(60, int(cfg.mcd_update_check_interval_sec))
        _write_state(cfg, state2)
        return msg, int(state2["next_check_ts"]) - now_s

    # Transport or protocol errors: avoid noisy retries.
    err_reason = str(decision.get("reason", status or "unknown")).strip()
    logging.warning("MCD update check failed: %s", err_reason)
    state["next_check_ts"] = now_s + max(120, int(cfg.mcd_update_check_interval_sec))
    _write_state(cfg, state)
    return None, int(state["next_check_ts"]) - now_s


def update_status(cfg: AgentConfig) -> dict[str, Any]:
    out = _read_state(cfg)
    if "active_mautic_processes" in out:
        active_mautic = _active_mautic_processes()
        if active_mautic:
            out["active_mautic_processes"] = active_mautic[:10]
        else:
            out.pop("active_mautic_processes", None)
    if "active_campaign_processes" in out:
        active_campaigns = _active_campaign_processes()
        if active_campaigns:
            out["active_campaign_processes"] = active_campaigns[:10]
        else:
            out.pop("active_campaign_processes", None)
    versions = _version_payload_for_config(cfg)
    out["current_version"] = versions.get("agent_version") or __version__
    out["running_version"] = versions.get("agent_running_version") or __version__
    out["installed_version"] = versions.get("agent_installed_version") or ""
    out["source_version"] = versions.get("agent_source_version") or ""
    out["version_mismatch"] = bool(versions.get("agent_version_mismatch"))
    current = str(out.get("current_version") or "")
    if (
        current
        and not bool(out.get("version_mismatch"))
        and str(out.get("last_status") or "") == "success"
        and str(out.get("last_target") or "") == current
    ):
        cluster_result = str(out.get("last_cluster_update_result") or "")
        if cluster_result.startswith("cluster update: waiting"):
            out["last_cluster_update_result"] = (
                f"update applied -> {current}; runtime package activated, service restart scheduled"
            )
    out.setdefault("policy", _update_policy(cfg))
    out.setdefault("auto_update_enabled", bool(cfg.mcd_auto_update_enabled))
    return out
