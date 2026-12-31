from __future__ import annotations

from datetime import datetime, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import tarfile
import tempfile
import time
from typing import Any

from dataclasses import replace

from mcd_agent.backup import _run_mydumper, _run_myloader, _verify_dump_dir
from mcd_agent.config import AgentConfig
from mcd_agent.db import MauticDB
from mcd_agent.install_readiness import collect_mautic_install_readiness
from mcd_agent.instance_fallback import write_fallback
from mcd_agent.inventory import InstanceInventory, ensure_seeded
from mcd_agent.localphp import parse_local_php
from mcd_agent.mautic_image_install import _mysql_admin_base, _mysql_exec, _quote_ident, _quote_sql
from mcd_agent.mautic_patch_stage import application_root
from mcd_agent.models import DBConfig
from mcd_agent.models import MauticInstall
from mcd_agent.nginx_external import write_nginx_vhost as _external_write_nginx_vhost

_write_nginx_vhost = _external_write_nginx_vhost
from mcd_agent.runtime_adapters import run_runtime_adapter, runtime_adapter_path
from mcd_agent.runtime_descriptor import descriptor_for_root
from mcd_agent.runtime_matrix import build_runtime_profile
from mcd_agent.source_operation import stable_source_operation
from mcd_agent.instance_uid import instance_uid_matches
from mcd_agent.instance_identity import validate_mcc_instance_uid, validate_instance_code, write_instance_identity, identity_readback


_MIN_TARGET_HEADROOM_BYTES = 5 * 1024 * 1024 * 1024
_DOMAIN_RE = re.compile(r"^(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
_DB_IDENT_RE = re.compile(r"^[A-Za-z0-9_$-]{1,64}$")
_MYSQL_DATE_FORMAT_GENERATED_RE = re.compile(
    r"GENERATED\s+ALWAYS\s+AS\s*\(\s*date_format\s*\(\s*`(?P<column>[^`]+)`\s*,\s*(?:_[A-Za-z0-9]+)?'(?P<fmt>[^']+)'\s*\)\s*\)",
    re.IGNORECASE,
)
LETSENCRYPT_ROOT = Path("/etc/letsencrypt")
MIGRATION_ROOT = Path("/var/www")
MIGRATION_TARGET_MARKER = ".mcd-instance-migration-target.json"


def _mcc_wire_host_name(config: AgentConfig) -> str:
    from mcd_agent.host_identity import resolve_agent_identity
    try:
        identity = resolve_agent_identity(config)
    except Exception:
        return str(getattr(config, "mcc_host_name", "") or "").strip()
    return str(identity.get("effective_mcc_host_name") or "").strip()


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _canonical_json_digest(value: dict[str, Any]) -> str:
    raw = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _migration_provenance(result: dict[str, Any]) -> dict[str, str]:
    """Create the stable migration binding before fallback receipts are added."""

    bound = {key: value for key, value in result.items() if key not in {"instance_fallback", "instance_fallbacks"}}
    return {
        "migration_receipt_revision": str(result.get("schema") or "mcd-instance-migration-result-v1"),
        "migration_receipt_digest": _canonical_json_digest(bound),
    }


def _fallback_completion(result: dict[str, Any]) -> dict[str, str]:
    """Return the shared post-success binding for a discrete relay.

    A relay's target-finalize stage deliberately does not write either static
    fallback.  MCC invokes the two fixed-role completion operations only after
    its target TLS/DNS and source-finalization gates both succeed.
    """

    return {
        "schema": "mcd-instance-fallback-completion-v1",
        "status": "ready",
        **_migration_provenance(result),
    }


def _local_migration_host(config: AgentConfig) -> str:
    return _mcc_wire_host_name(config) or (socket.gethostname() or "localhost").strip() or "localhost"


def _migration_runtime_user(config: AgentConfig, instance: MauticInstall | None) -> str:
    user = str((instance.runtime_user if instance is not None else "") or getattr(config, "mautic_run_as_user", "") or "").strip()
    if not user:
        raise RuntimeError("migration fallback runtime user is unavailable")
    return user


def _instance_at_root(config: AgentConfig, root: Path) -> MauticInstall | None:
    inventory = InstanceInventory(config.state_db_path)
    try:
        for instance in inventory.list_instances():
            try:
                if Path(instance.root).resolve() == root.resolve():
                    return instance
            except OSError:
                continue
    finally:
        inventory.close()
    return None


def _fallback_application_root(root: Path) -> Path:
    try:
        return application_root(root).resolve()
    except Exception as exc:
        raise RuntimeError("migration fallback application root is unavailable") from exc


def _write_target_migration_fallback(
    config: AgentConfig,
    *,
    target: Path,
    domains: list[str],
    install_type: str | None,
    provenance: dict[str, str],
) -> dict[str, Any]:
    instance = _instance_at_root(config, target)
    root = _fallback_application_root(target)
    domain = str((domains[0] if domains else "") or (instance.primary_domain if instance is not None else "")).strip()
    if not domain:
        raise RuntimeError("migration fallback canonical domain is unavailable")
    target_host = _local_migration_host(config)
    return write_fallback(
        canonical_domain=domain,
        instance_uid=str(instance.instance_uid or "") if instance is not None else None,
        instance_code=None,
        application_root=str(root),
        install_type=str((instance.install_type if instance is not None else "") or install_type or "unknown"),
        local_host=target_host,
        local_root=str(root),
        active_host=target_host,
        active_root=str(root),
        role="active",
        runtime_user=_migration_runtime_user(config, instance),
        **provenance,
    )


def write_target_migration_fallback(
    config: AgentConfig,
    *,
    target_root: str,
    canonical_domain: str,
    install_type: str | None,
    migration_receipt_revision: str,
    migration_receipt_digest: str,
) -> dict[str, Any]:
    """Write the active target receipt after external migration completion.

    This command is intentionally separate from ``target-finalize``.  It is
    called only after MCC has accepted target TLS/DNS and source-finalization
    receipts; it performs no discovery outside the exact supplied target root.
    """

    target = Path(target_root).resolve()
    return _write_target_migration_fallback(
        config,
        target=target,
        domains=[canonical_domain],
        install_type=install_type,
        provenance={
            "migration_receipt_revision": migration_receipt_revision,
            "migration_receipt_digest": migration_receipt_digest,
        },
    )


def write_source_migration_fallback(
    config: AgentConfig,
    *,
    source_root: str,
    canonical_domain: str,
    active_host: str,
    active_root: str,
    install_type: str | None,
    migration_receipt_revision: str,
    migration_receipt_digest: str,
) -> dict[str, Any]:
    """Write the source artifact binding after a completed target migration.

    This is intentionally an explicit migration-finalization operation.  It
    never discovers historical instances, infers DNS, or changes inventory.
    """

    inventory = InstanceInventory(config.state_db_path)
    try:
        ensure_seeded(inventory, config)
        instance = _select_instance(inventory.list_instances(), source_root, host_name=_mcc_wire_host_name(config))
    finally:
        inventory.close()
    root = _fallback_application_root(Path(instance.root))
    return write_fallback(
        canonical_domain=canonical_domain,
        instance_uid=str(instance.instance_uid or "") or None,
        instance_code=None,
        application_root=str(root),
        install_type=str(instance.install_type or install_type or "unknown"),
        local_host=_local_migration_host(config),
        local_root=str(root),
        active_host=active_host,
        active_root=str(Path(active_root).resolve()),
        role="migration_artifact",
        runtime_user=_migration_runtime_user(config, instance),
        migration_receipt_revision=migration_receipt_revision,
        migration_receipt_digest=migration_receipt_digest,
    )


def _run(args: list[str], *, timeout_sec: int = 30) -> tuple[int, str]:
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout_sec, check=False)
    except Exception as exc:
        return 1, str(exc)
    return int(proc.returncode), ((proc.stdout or "") + (proc.stderr or "")).strip()


def _run_checked(args: list[str], *, timeout_sec: int = 300, input_text: str | None = None) -> str:
    kwargs: dict[str, Any] = {
        "input": input_text,
        "capture_output": True,
        "text": True,
        "check": False,
    }
    if timeout_sec > 0:
        kwargs["timeout"] = timeout_sec
    proc = subprocess.run(args, **kwargs)
    out = ((proc.stdout or "") + (proc.stderr or "")).strip()
    if proc.returncode != 0:
        raise RuntimeError(f"command failed rc={proc.returncode}: {' '.join(args[:4])} :: {out[-2000:]}")
    return out


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except Exception:
        return int(default)


def _is_local_db_host(host: str | None) -> bool:
    h = str(host or "").strip().lower()
    return h in {"", "localhost", "127.0.0.1", "::1", "_"}


def _clean_domain(raw: str) -> str:
    domain = str(raw or "").strip().lower().rstrip(".")
    if not domain or not _DOMAIN_RE.match(domain):
        raise RuntimeError(f"invalid domain: {raw}")
    return domain


def _json_domains(raw: str | None) -> list[str]:
    try:
        parsed = json.loads(str(raw or "[]"))
    except Exception:
        parsed = []
    out: list[str] = []
    seen: set[str] = set()
    if not isinstance(parsed, list):
        parsed = []
    for item in parsed:
        d = _clean_domain(str(item or ""))
        if d not in seen:
            seen.add(d)
            out.append(d)
    return out


def _path_is_below(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _canonical_migration_target(domains: list[str], instance_code: str | None = None) -> Path | None:
    if instance_code:
        validate_instance_code(instance_code)
        # Clean targets use the exact root allocated by MCC; no path formula
        # or replacement identity is generated by the agent.
        return None
    if not domains:
        return None
    return (MIGRATION_ROOT / domains[0] / "public_html").resolve(strict=False)


def _migration_target_marker(target: Path) -> Path:
    return target / MIGRATION_TARGET_MARKER


def _migration_target_owned(target: Path) -> bool:
    marker = _migration_target_marker(target)
    if not marker.is_file():
        return False
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return (
        isinstance(data, dict)
        and data.get("schema") == "mcd-instance-migration-target-v1"
        and data.get("state") in {"in_progress", "failed"}
    )


def _utc_archive_path(path: Path) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    candidate = path.with_name(f"{stamp}-{path.name}")
    index = 2
    while candidate.exists():
        candidate = path.with_name(f"{stamp}-{path.name}-{index}")
        index += 1
    return candidate


def _archive_migration_target(target: Path) -> Path:
    if not _migration_target_owned(target):
        raise RuntimeError(f"target is not an unfinished MCD migration target: {target}")
    archive = _utc_archive_path(target)
    target.rename(archive)
    return archive


def _write_migration_target_marker(target: Path, *, domains: list[str], source_root: str = "",
                                   instance_uid: str | None = None, instance_code: str | None = None) -> Path:
    if bool(instance_uid) != bool(instance_code):
        raise RuntimeError("instance_uid and instance_code must be supplied together by MCC")
    identity = {"instance_uid": validate_mcc_instance_uid(instance_uid), "instance_code": validate_instance_code(instance_code)} if instance_uid else {}
    marker = _migration_target_marker(target)
    marker.write_text(
        json.dumps(
            {
                "schema": "mcd-instance-migration-target-v1",
                **identity,
                "state": "in_progress",
                "domains": domains,
                "source_root": source_root,
                "created_at_utc": _utc_now(),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return marker


def _mark_migration_target_failed(target: Path, error: str) -> None:
    marker = _migration_target_marker(target)
    if not marker.is_file():
        return
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(data, dict) or data.get("schema") != "mcd-instance-migration-target-v1":
        return
    data["state"] = "failed"
    data["error"] = str(error)[-2000:]
    data["failed_at_utc"] = _utc_now()
    try:
        marker.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except OSError:
        return


def _mark_migration_target_prepared(target: Path) -> None:
    marker = _migration_target_marker(target)
    data = json.loads(marker.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema") != "mcd-instance-migration-target-v1" or data.get("state") != "in_progress":
        raise RuntimeError("migration target is not in progress")
    data["phase"] = "target_prepared"
    data["prepared_at_utc"] = _utc_now()
    marker.write_text(json.dumps(data, ensure_ascii=True) + "\n", encoding="utf-8")


def _prepare_migration_target(
    target: Path,
    *,
    domains: list[str],
    claim: bool,
    source_root: str = "",
    instance_uid: str | None = None,
    instance_code: str | None = None,
) -> Path | None:
    """Validate a new target and claim only MCD-owned unfinished residue."""
    managed = _path_is_below(target, MIGRATION_ROOT)
    if bool(instance_uid) != bool(instance_code):
        raise RuntimeError("instance_uid and instance_code must be supplied together by MCC")
    if instance_uid:
        validate_mcc_instance_uid(instance_uid)
        validate_instance_code(instance_code)
    canonical = _canonical_migration_target(domains, instance_code)
    if managed and not domains:
        raise RuntimeError("new /var/www migration target requires a domain")
    if managed and not target.exists() and canonical is not None and target != canonical:
        raise RuntimeError(
            f"new migration target must use canonical full-FQDN path {canonical}, got {target}"
        )

    archived: Path | None = None
    if target.exists():
        if target.is_symlink() or not target.is_dir():
            raise RuntimeError(f"target root is occupied by a non-directory: {target}")
        if not claim:
            if any(target.iterdir()):
                raise RuntimeError(f"target root already exists and is not empty: {target}")
            if managed and canonical is not None and target != canonical:
                raise RuntimeError(f"new migration target must use canonical path {canonical}, got {target}")
            return None
        if _migration_target_owned(target):
            archived = _archive_migration_target(target)
        elif any(target.iterdir()):
            raise RuntimeError(f"target root already exists and is not empty: {target}")
        else:
            if managed and canonical is not None and target != canonical:
                raise RuntimeError(
                    f"new migration target must use canonical full-FQDN path {canonical}, got {target}"
                )
            target.rmdir()

    if claim:
        target.mkdir(parents=True, exist_ok=True)
        if managed:
            _write_migration_target_marker(target, domains=domains, source_root=source_root, instance_uid=instance_uid, instance_code=instance_code)
    return archived


def _finish_migration_target(target: Path) -> None:
    marker = _migration_target_marker(target)
    if marker.is_file():
        marker.unlink()


def _local_php_path(root: Path) -> Path:
    for rel in ("config/local.php", "app/config/local.php", "docroot/config/local.php"):
        p = root / rel
        if p.exists():
            return p
    raise RuntimeError(f"local.php not found under {root}")


def _db_from_local_php(root: Path) -> DBConfig:
    data = parse_local_php(str(_local_php_path(root)))
    host = str(data.get("db_host") or "localhost").strip() or "localhost"
    name = str(data.get("db_name") or "").strip()
    user = str(data.get("db_user") or "").strip()
    password = str(data.get("db_password") or "")
    prefix = str(data.get("db_table_prefix") or "")
    port = _safe_int(data.get("db_port"), 3306) or 3306
    if not (name and user and password):
        raise RuntimeError("local.php DB credentials are incomplete")
    if not _is_local_db_host(host):
        raise RuntimeError(f"only local source/target DB is supported for migration, got db_host={host}")
    return DBConfig(host="localhost", port=port, name=name, user=user, password=password, table_prefix=prefix)


def _target_db_from_values(*, source_db: DBConfig, name: str | None, user: str | None, password: str | None) -> DBConfig:
    db_name = str(name or source_db.name or "").strip()
    db_user = str(user or db_name or source_db.user or "").strip()
    db_password = str(password or "").strip() or secrets.token_urlsafe(24)
    if not _DB_IDENT_RE.match(db_name):
        raise RuntimeError(f"invalid target database name: {db_name}")
    if not _DB_IDENT_RE.match(db_user):
        raise RuntimeError(f"invalid target database user: {db_user}")
    return DBConfig(
        host="localhost",
        port=int(source_db.port or 3306),
        name=db_name,
        user=db_user,
        password=db_password,
        table_prefix=source_db.table_prefix,
    )


def _target_db_from_direct_values(*, name: str | None, user: str | None, password: str | None) -> DBConfig:
    db_name = str(name or "").strip()
    db_user = str(user or db_name or "").strip()
    db_password = str(password or "").strip()
    if not _DB_IDENT_RE.match(db_name):
        raise RuntimeError(f"invalid target database name: {db_name}")
    if not _DB_IDENT_RE.match(db_user):
        raise RuntimeError(f"invalid target database user: {db_user}")
    if not db_password:
        raise RuntimeError("target database password is required")
    return DBConfig(
        host="localhost",
        port=3306,
        name=db_name,
        user=db_user,
        password=db_password,
        table_prefix="",
    )


def _patch_local_php_db(root: Path, db: DBConfig) -> None:
    path = _local_php_path(root)
    text = path.read_text(encoding="utf-8", errors="ignore")
    replacements = {
        "db_host": "localhost",
        "db_port": str(int(db.port or 3306)),
        "db_name": db.name,
        "db_user": db.user,
        "db_password": db.password,
    }
    for key, value in replacements.items():
        pattern = rf"(['\"]{re.escape(key)}['\"]\s*=>\s*)['\"][^'\"]*['\"]"
        new_text, count = re.subn(pattern, lambda m, v=value: m.group(1) + _quote_sql(v), text, count=1)
        if count <= 0:
            raise RuntimeError(f"local.php key not found: {key}")
        text = new_text
    path.write_text(text, encoding="utf-8")


def _patch_local_php_instance_paths(root: Path) -> list[str]:
    path = _local_php_path(root)
    root = root.resolve()
    media_root = _nginx_web_root(root) / "media" / "files"
    replacements = {
        "cache_path": root / "var" / "cache",
        "log_path": root / "var" / "logs",
        "tmp_path": root / "var" / "tmp",
        "import_campaigns_dir": root / "var" / "import",
        "import_leads_dir": root / "var" / "import",
        "upload_dir": media_root,
        "contact_export_dir": media_root / "temp",
        "report_temp_dir": media_root / "temp",
        "form_upload_dir": media_root / "form",
    }
    text = path.read_text(encoding="utf-8", errors="ignore")
    changed: list[str] = []
    for key, value_path in replacements.items():
        value = str(value_path)
        pattern = rf"(['\"]{re.escape(key)}['\"]\s*=>\s*)['\"][^'\"]*['\"]"
        new_text, count = re.subn(pattern, lambda m, v=value: m.group(1) + _quote_sql(v), text, count=1)
        if count > 0 and new_text != text:
            changed.append(key)
            text = new_text
    if changed:
        path.write_text(text, encoding="utf-8")
        for value_path in replacements.values():
            value_path.mkdir(parents=True, exist_ok=True)
    return changed


def _quote_for_ssh(value: str) -> str:
    import shlex

    return shlex.quote(str(value))


def _ssh_base(*, source_ssh_user: str, source_address: str, source_ssh_port: int, source_ssh_key_file: str) -> list[str]:
    return [
        "ssh",
        "-i",
        source_ssh_key_file,
        "-p",
        str(int(source_ssh_port or 22)),
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        "ConnectTimeout=10",
        "-o",
        "ServerAliveInterval=15",
        "-o",
        "ServerAliveCountMax=2",
        f"{source_ssh_user}@{source_address}",
    ]


def _remote_mcd(
    *,
    source_ssh_user: str,
    source_address: str,
    source_ssh_port: int,
    source_ssh_key_file: str,
    args: list[str],
    timeout_sec: int = 120,
) -> str:
    inner = "mcd-cli " + " ".join(_quote_for_ssh(x) for x in args)
    remote = f"if command -v sudo >/dev/null 2>&1; then sudo -n {inner}; else {inner}; fi"
    return _run_checked(
        [
            *_ssh_base(
                source_ssh_user=source_ssh_user,
                source_address=source_address,
                source_ssh_port=source_ssh_port,
                source_ssh_key_file=source_ssh_key_file,
            ),
            "bash",
            "-lc",
            remote,
        ],
        timeout_sec=timeout_sec,
    )


def _rsync_from_source(
    *,
    source_ssh_user: str,
    source_address: str,
    source_ssh_port: int,
    source_ssh_key_file: str,
    source_path: str,
    target_path: Path,
    delete: bool,
    excludes: list[str] | None = None,
) -> None:
    target_path.mkdir(parents=True, exist_ok=True)
    ssh_cmd = (
        f"ssh -i {_quote_for_ssh(source_ssh_key_file)} -p {int(source_ssh_port or 22)} "
        "-o BatchMode=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=10 "
        "-o ServerAliveInterval=15 -o ServerAliveCountMax=2"
    )
    cmd = [
        "rsync",
        "-aH",
        "--numeric-ids",
        "--partial",
        "--inplace",
        "-e",
        ssh_cmd,
    ]
    if delete:
        cmd.append("--delete")
    for pattern in list(excludes or []):
        cmd.extend(["--exclude", pattern])
    cmd.extend([f"{source_ssh_user}@{source_address}:{source_path.rstrip('/')}/", str(target_path) + "/"])
    _run_checked(cmd, timeout_sec=0)


def _find_free_local_port() -> int:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _open_source_db_tunnel(
    *,
    source_ssh_user: str,
    source_address: str,
    source_ssh_port: int,
    source_ssh_key_file: str,
    source_db_port: int,
) -> tuple[subprocess.Popen[Any], int]:
    local_port = _find_free_local_port()
    ssh = _ssh_base(
        source_ssh_user=source_ssh_user,
        source_address=source_address,
        source_ssh_port=source_ssh_port,
        source_ssh_key_file=source_ssh_key_file,
    )
    proc = subprocess.Popen(
        [
            *ssh[:-1],
            "-N",
            "-L",
            f"127.0.0.1:{local_port}:127.0.0.1:{int(source_db_port or 3306)}",
            ssh[-1],
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.time() + 12
    while time.time() < deadline:
        if proc.poll() is not None:
            err = ""
            try:
                _out, err = proc.communicate(timeout=1)
            except Exception:
                pass
            raise RuntimeError(f"source DB SSH tunnel failed: {err.strip()}")
        rc, _out = _run(["bash", "-lc", f"</dev/tcp/127.0.0.1/{local_port}"], timeout_sec=2)
        if rc == 0:
            return proc, local_port
        time.sleep(0.25)
    proc.terminate()
    raise RuntimeError("source DB SSH tunnel did not become ready")


def _close_proc(proc: subprocess.Popen[Any] | None) -> None:
    if proc is None:
        return
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()


def _prepare_target_db(db: DBConfig) -> None:
    _mysql_exec(f"DROP DATABASE IF EXISTS {_quote_ident(db.name)}")
    _mysql_exec(f"CREATE DATABASE {_quote_ident(db.name)} CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
    for host in ("localhost", "127.0.0.1"):
        _mysql_exec(
            "CREATE USER IF NOT EXISTS "
            + _quote_sql(db.user)
            + f"@'{host}' IDENTIFIED BY "
            + _quote_sql(db.password)
        )
        _mysql_exec(
            "ALTER USER "
            + _quote_sql(db.user)
            + f"@'{host}' IDENTIFIED BY "
            + _quote_sql(db.password)
        )
        _mysql_exec(f"GRANT ALL PRIVILEGES ON {_quote_ident(db.name)}.* TO {_quote_sql(db.user)}@'{host}'")
    _mysql_exec("FLUSH PRIVILEGES")


def _assert_safe_target_wipe_path(target: Path) -> None:
    resolved = target.resolve()
    protected = {
        Path("/"),
        Path("/var"),
        Path("/var/www"),
        Path("/etc"),
        Path("/usr"),
        Path("/opt"),
        Path("/home"),
        Path("/root"),
        Path("/tmp"),
    }
    if resolved in protected:
        raise RuntimeError(f"refusing to wipe protected target path: {resolved}")
    if len(resolved.parts) < 3:
        raise RuntimeError(f"refusing to wipe shallow target path: {resolved}")


def preflight_target_relay(
    *,
    target_root: str,
    target_db_name: str,
    wipe_target_root: bool = False,
    wipe_target_db: bool = False,
    runtime_adapter: str | None = None,
    runtime: str | None = None,
    install_type: str | None = None,
    image_ref: str | None = None,
    domains_json: str = "[]",
    instance_uid: str | None = None,
    instance_code: str | None = None,
) -> dict[str, Any]:
    if not Path(target_root).is_absolute():
        raise RuntimeError("target root must be absolute")
    target = Path(target_root).resolve()
    domains = _json_domains(domains_json)
    if bool(instance_uid) != bool(instance_code):
        raise RuntimeError("instance_uid and instance_code must be supplied together by MCC")
    if instance_uid:
        validate_mcc_instance_uid(instance_uid)
        validate_instance_code(instance_code)

    problems: list[str] = []
    cleanup: list[str] = []
    adapter_result: dict[str, Any] = {}
    required_commands = ("tar", "gzip") if runtime_adapter else ("tar", "gzip", "nginx", "php")
    for cmd in required_commands:
        if not shutil.which(cmd):
            problems.append(f"missing command: {cmd}")
    if not _DB_IDENT_RE.match(str(target_db_name or "")):
        problems.append(f"invalid target database name: {target_db_name}")
    if runtime_adapter:
        try:
            runtime_adapter_path(runtime_adapter)
            adapter_result = run_runtime_adapter(
                runtime_adapter,
                operation="target-preflight",
                payload={
                    "target_root": str(target),
                    "instance_uid": str(instance_uid or ""),
                    "instance_code": str(instance_code or ""),
                    "target_db_name": str(target_db_name or ""),
                    "runtime": str(runtime or "host").strip().lower() or "host",
                    "install_type": str(install_type or "unknown").strip().lower() or "unknown",
                    "image_ref": str(image_ref or ""),
                    "domains": _json_domains(domains_json),
                },
                timeout_sec=120,
            )
        except Exception as exc:
            problems.append(f"runtime adapter preflight failed: {exc}")

    # Preflight is read-only, including when legacy callers supply wipe flags.
    # Occupied roots/databases require a separate exact cleanup operation.
    if problems:
        return {
            "schema": "mcd-instance-migration-target-preflight-v1",
            "mutation_started": False,
            "ok": False,
            "target_root": str(target),
                    "instance_uid": str(instance_uid or ""),
                    "instance_code": str(instance_code or ""),
            "target_db_name": str(target_db_name or ""),
            "domains": domains,
            "wipe_target_root": bool(wipe_target_root),
            "wipe_target_db": bool(wipe_target_db),
            "cleanup": cleanup,
            "runtime_adapter": str(runtime_adapter or ""),
            "adapter": adapter_result,
            "problems": problems,
        }
    try:
        if Path(target_root).is_symlink():
            raise RuntimeError("target root is a symlink")
        if _path_is_below(target, MIGRATION_ROOT):
            _prepare_migration_target(
                target,
                domains=domains,
                claim=False,
                instance_uid=instance_uid,
                instance_code=instance_code,
            )
        elif target.exists() and (not target.is_dir() or any(target.iterdir())):
            problems.append(f"target root already exists and is not empty: {target}")
    except Exception as exc:
        problems.append(f"target root preflight failed: {exc}")
    if _DB_IDENT_RE.match(str(target_db_name or "")):
        try:
            if _target_db_exists(str(target_db_name)):
                problems.append(f"target database already exists: {target_db_name}")
        except Exception as exc:
            problems.append(f"target database preflight failed: {exc}")
    return {
        "schema": "mcd-instance-migration-target-preflight-v1",
        "mutation_started": False,
        "ok": not problems,
        "target_root": str(target),
                    "instance_uid": str(instance_uid or ""),
                    "instance_code": str(instance_code or ""),
        "target_db_name": str(target_db_name or ""),
        "domains": domains,
        "wipe_target_root": bool(wipe_target_root),
        "wipe_target_db": bool(wipe_target_db),
        "cleanup": cleanup,
        "runtime_adapter": str(runtime_adapter or ""),
        "adapter": adapter_result,
        "problems": problems,
    }


def _target_db_exists(db_name: str) -> bool:
    safe = str(db_name or "").replace("'", "''")
    out = _mysql_exec(f"SELECT SCHEMA_NAME FROM INFORMATION_SCHEMA.SCHEMATA WHERE SCHEMA_NAME='{safe}'")
    return bool(str(out or "").strip())


@stable_source_operation
def stream_source_files(config: AgentConfig, *, selector: str | None, output: Any) -> int:
    inv = InstanceInventory(config.state_db_path)
    ensure_seeded(inv, config)
    inst = _select_instance(inv.list_instances(), selector, host_name=_mcc_wire_host_name(config))
    root = Path(inst.root).resolve()
    if not root.exists() or not root.is_dir():
        raise RuntimeError(f"source root is not a directory: {root}")
    cmd = [
        "tar",
        "--exclude=./var/cache",
        "--exclude=./var/logs",
        "--exclude=./var/tmp",
        "--exclude=./var/spool",
        "--exclude=./app/cache",
        "--exclude=./app/logs",
        "--exclude=./.git",
        "--exclude=./.mcd-runtime.json",
        "-C",
        str(root),
        "-czf",
        "-",
        ".",
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdout is not None
    try:
        shutil.copyfileobj(proc.stdout, output)
    finally:
        proc.stdout.close()
    err = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr is not None else ""
    rc = int(proc.wait())
    if rc != 0:
        raise RuntimeError(f"source file stream failed rc={rc}: {err.strip()}")
    return rc


def receive_target_files(
    *,
    target_root: str,
    input_stream: Any,
    wipe_target: bool = False,
    domains_json: str = "[]",
    instance_uid: str | None = None,
    instance_code: str | None = None,
    operation_id: str = "",
    target_db_name: str = "",
    target_db_user: str = "",
) -> dict[str, Any]:
    if not Path(target_root).is_absolute():
        raise RuntimeError("target root must be absolute")
    target = Path(target_root).resolve()
    domains = _json_domains(domains_json)
    if bool(instance_uid) != bool(instance_code):
        raise RuntimeError("instance_uid and instance_code must be supplied together by MCC")
    if instance_uid:
        validate_mcc_instance_uid(instance_uid)
        validate_instance_code(instance_code)

    operation_binding = None
    if operation_id:
        from mcd_agent.migration_target_operation import target_operation_binding
        operation_binding = target_operation_binding(
            operation_id=operation_id, target=target, domains=domains,
            instance_uid=instance_uid, instance_code=instance_code,
            target_db_name=target_db_name, target_db_user=target_db_user,
        )
        canonical = _canonical_migration_target(domains, instance_code)
        if str(target) != str(Path(target_root)) or (canonical is not None and canonical != target) or Path(target_root).is_symlink() or not _path_is_below(target, MIGRATION_ROOT) or target == MIGRATION_ROOT:
            raise ValueError("target_cleanup_binding_invalid")
        if target.exists() and any(target.iterdir()):
            raise ValueError("target_cleanup_ownership_mismatch")

    archived: Path | None = None
    if _path_is_below(target, MIGRATION_ROOT):
        archived = _prepare_migration_target(target, domains=domains, claim=True, instance_uid=instance_uid, instance_code=instance_code)
    else:
        if wipe_target and target.exists():
            shutil.rmtree(target)
        if target.exists() and any(target.iterdir()):
            raise RuntimeError(f"target root already exists and is not empty: {target}")
        target.mkdir(parents=True, exist_ok=True)
        if instance_uid:
            _write_migration_target_marker(target, domains=domains, instance_uid=instance_uid, instance_code=instance_code)
    operation_marker = None
    if operation_binding is not None:
        from mcd_agent.migration_target_operation import bind_received_target
        operation_marker = bind_received_target(_migration_target_marker(target), operation_binding)
    proc = subprocess.Popen(["tar", "-xzf", "-", "-C", str(target)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdin is not None
    try:
        shutil.copyfileobj(input_stream, proc.stdin)
        proc.stdin.close()
        proc.stdin = None
        out_b, err_b = proc.communicate()
    except Exception:
        if proc.stdin is not None:
            try:
                proc.stdin.close()
            except Exception:
                pass
            proc.stdin = None
        proc.kill()
        out_b, err_b = proc.communicate()
        if operation_marker is not None:
            from mcd_agent.migration_target_operation import atomic_marker_write
            atomic_marker_write(_migration_target_marker(target), operation_marker)
        raise
    if operation_marker is not None:
        from mcd_agent.migration_target_operation import atomic_marker_write
        atomic_marker_write(_migration_target_marker(target), operation_marker)
    if proc.returncode != 0:
        out = ((out_b or b"") + (err_b or b"")).decode("utf-8", errors="replace").strip()
        raise RuntimeError("target file extraction failed: " + out)
    if operation_binding is not None:
        from mcd_agent.instance_identity import rebind_received_instance_state
        rebind_received_instance_state(target, instance_uid=instance_uid, instance_code=instance_code,
                                      primary_domain=domains[0])
    if instance_uid:
        write_instance_identity(target, instance_uid=instance_uid, instance_code=instance_code,
                                primary_domain=domains[0] if domains else None)
    return {
        **({"operation_id": operation_id, "target_db_name": target_db_name, "target_db_user": target_db_user} if operation_id else {}),
        "schema": "mcd-instance-migration-target-files-v1",
        "ok": True,
        "target_root": str(target),
                    "instance_uid": str(instance_uid or ""),
                    "instance_code": str(instance_code or ""),
        "wipe_target": bool(wipe_target),
        "target_archive_root": str(archived) if archived is not None else "",
    }


def _letsencrypt_paths_for_domains(domains: list[str]) -> list[Path]:
    root = LETSENCRYPT_ROOT
    wanted = {str(domain or "").strip().lower().rstrip(".") for domain in domains if str(domain or "").strip()}
    paths: list[Path] = []
    seen: set[str] = set()
    live_names: list[str] = []

    # Preserve the old direct-name lookup for certificates issued specifically
    # for a migrated domain, then add every certificate whose SAN covers it.
    for domain in domains:
        name = str(domain or "").strip().lower().rstrip(".")
        if name and (root / "live" / name).exists():
            live_names.append(name)
    live_root = root / "live"
    if live_root.is_dir():
        for live_dir in sorted(live_root.iterdir(), key=lambda item: item.name):
            if not live_dir.is_dir() or not wanted.intersection(_certificate_dns_names(live_dir / "fullchain.pem")):
                continue
            live_names.append(live_dir.name)

    for name in live_names:
        for rel in (Path("live") / name, Path("archive") / name, Path("renewal") / f"{name}.conf"):
            path = root / rel
            key = str(path)
            if key in seen or not path.exists():
                continue
            seen.add(key)
            paths.append(path)
    return paths


def _certificate_dns_names(cert_path: Path) -> set[str]:
    if not cert_path.exists():
        return set()
    rc, out = _run(["openssl", "x509", "-in", str(cert_path), "-noout", "-ext", "subjectAltName"], timeout_sec=20)
    if rc != 0:
        return set()
    return {match.lower().rstrip(".") for match in re.findall(r"DNS:([^,\s]+)", out, flags=re.IGNORECASE)}


def _certificate_is_current(cert_path: Path) -> bool:
    if not cert_path.exists():
        return False
    rc, _out = _run(["openssl", "x509", "-in", str(cert_path), "-noout", "-checkend", "0"], timeout_sec=20)
    return rc == 0


def _matching_live_certificate(domains: list[str], *, require_current: bool) -> Path | None:
    if not domains:
        return None
    primary = str(domains[0] or "").strip().lower().rstrip(".")
    if not primary:
        return None
    live_root = LETSENCRYPT_ROOT / "live"
    if not live_root.is_dir():
        return None
    candidates: list[Path] = []
    direct = live_root / primary
    if direct.is_dir():
        candidates.append(direct)
    candidates.extend(path for path in sorted(live_root.iterdir(), key=lambda item: item.name) if path.is_dir() and path != direct)
    for live_dir in candidates:
        cert_path = live_dir / "fullchain.pem"
        key_path = live_dir / "privkey.pem"
        if not key_path.exists() or primary not in _certificate_dns_names(cert_path):
            continue
        if require_current and not _certificate_is_current(cert_path):
            continue
        return live_dir
    return None


def stream_source_letsencrypt(*, domains_json: str, output: Any) -> int:
    domains = _json_domains(domains_json)
    with tarfile.open(fileobj=output, mode="w|gz", dereference=False) as tf:
        for path in _letsencrypt_paths_for_domains(domains):
            tf.add(path, arcname=str(path).lstrip("/"), recursive=True)
    return 0


def _safe_tar_member_target(root: Path, member_name: str) -> Path:
    if not member_name or member_name.startswith("/"):
        raise RuntimeError(f"unsafe tar member path: {member_name}")
    if any(part == ".." for part in Path(member_name).parts):
        raise RuntimeError(f"unsafe tar member path: {member_name}")
    target = (root / member_name).resolve()
    root_resolved = root.resolve()
    try:
        target.relative_to(root_resolved)
    except ValueError as exc:
        raise RuntimeError(f"unsafe tar member path: {member_name}") from exc
    return target


def receive_target_letsencrypt(*, input_stream: Any) -> dict[str, Any]:
    root = Path("/")
    extracted = 0
    with tarfile.open(fileobj=input_stream, mode="r|gz") as tf:
        for member in tf:
            _safe_tar_member_target(root, member.name)
            tf.extract(member, path=root)
            extracted += 1
    return {"schema": "mcd-instance-migration-target-letsencrypt-v1", "ok": True, "extracted": extracted}


@stable_source_operation
def stream_source_db(config: AgentConfig, *, selector: str | None, output: Any) -> int:
    inv = InstanceInventory(config.state_db_path)
    ensure_seeded(inv, config)
    inst = _select_instance(inv.list_instances(), selector, host_name=_mcc_wire_host_name(config))
    # Runtime descriptors translate container-only DB endpoints to the
    # host-side address MCD can actually reach.  Re-reading local.php here
    # would discard that translation (for example 172.30.0.1 -> 127.0.0.1)
    # and makes Docker migrations fail even though inventory and probes work.
    source_db = inst.db or _db_from_local_php(Path(inst.root).resolve())
    if not _is_local_db_host(source_db.host):
        raise RuntimeError(
            f"only a host-local source DB is supported for migration, got db_host={source_db.host}"
        )
    with tempfile.TemporaryDirectory(prefix="mcd-migrate-source-db-") as td:
        defaults = Path(td) / "db.cnf"
        defaults.write_text(
            "[client]\n"
            f"user={source_db.user}\n"
            f"password={source_db.password}\n"
            f"host={source_db.host or 'localhost'}\n"
            f"port={int(source_db.port or 3306)}\n",
            encoding="utf-8",
        )
        defaults.chmod(0o600)
        dump_bin = shutil.which("mariadb-dump") or shutil.which("mysqldump")
        if not dump_bin:
            raise RuntimeError("mariadb-dump or mysqldump is required for source database stream")
        proc = subprocess.Popen(
            [
                dump_bin,
                f"--defaults-extra-file={defaults}",
                "--single-transaction",
                "--quick",
                "--routines",
                "--triggers",
                source_db.name,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert proc.stdout is not None
        try:
            with gzip.GzipFile(fileobj=output, mode="wb") as gz:
                shutil.copyfileobj(proc.stdout, gz)
        finally:
            proc.stdout.close()
        err = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr is not None else ""
        rc = int(proc.wait())
        if rc != 0:
            raise RuntimeError(f"source database stream failed rc={rc}: {err.strip()}")
        return rc


def _mysql_generated_date_format_replacement(column: str, fmt: str) -> str | None:
    col = "`" + str(column).replace("`", "``") + "`"
    if fmt == "%Y-%m-%d %H:00":
        expr = f"timestamp(date({col}), maketime(hour({col}),0,0))"
    elif fmt == "%Y-%m-%d":
        expr = f"date({col})"
    elif fmt == "%Y %U":
        expr = f"concat(year({col}),' ',lpad(week({col},0),2,'0'))"
    elif fmt == "%Y-%m":
        expr = f"concat(year({col}),'-',lpad(month({col}),2,'0'))"
    elif fmt == "%Y":
        expr = f"year({col})"
    else:
        return None
    return f"GENERATED ALWAYS AS ({expr})"


def _rewrite_mysql_generated_date_format_sql_line(line: str) -> str:
    def repl(match: re.Match[str]) -> str:
        replacement = _mysql_generated_date_format_replacement(match.group("column"), match.group("fmt"))
        return replacement or match.group(0)

    return _MYSQL_DATE_FORMAT_GENERATED_RE.sub(repl, line)


def _iter_mysql_generated_date_format_compat_sql(lines: Any) -> Any:
    for raw in lines:
        if isinstance(raw, bytes):
            text = raw.decode("utf-8", errors="surrogateescape")
            yield _rewrite_mysql_generated_date_format_sql_line(text).encode("utf-8", errors="surrogateescape")
        else:
            yield _rewrite_mysql_generated_date_format_sql_line(str(raw)).encode("utf-8", errors="surrogateescape")


def import_target_db_stream(*, target_db_name: str, target_db_user: str, target_db_password: str, input_stream: Any) -> dict[str, Any]:
    target_db = _target_db_from_direct_values(name=target_db_name, user=target_db_user, password=target_db_password)
    _prepare_target_db(target_db)
    proc = subprocess.Popen([*_mysql_admin_base(), target_db.name], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdin is not None
    try:
        with gzip.GzipFile(fileobj=input_stream, mode="rb") as gz:
            for chunk in _iter_mysql_generated_date_format_compat_sql(gz):
                proc.stdin.write(chunk)
        proc.stdin.close()
        proc.stdin = None
        out_b, err_b = proc.communicate()
    except Exception:
        if proc.stdin is not None:
            try:
                proc.stdin.close()
            except Exception:
                pass
            proc.stdin = None
        proc.kill()
        out_b, err_b = proc.communicate()
        out = ((out_b or b"") + (err_b or b"")).decode("utf-8", errors="replace").strip()
        raise RuntimeError("target database import failed" + (": " + out if out else ""))
    if proc.returncode != 0:
        out = ((out_b or b"") + (err_b or b"")).decode("utf-8", errors="replace").strip()
        raise RuntimeError("target database import failed: " + out)
    return {"schema": "mcd-instance-migration-target-db-v1", "ok": True, "target_db_name": target_db.name, "target_db_user": target_db.user}


@stable_source_operation
def finalize_target_relay(
    config: AgentConfig,
    *,
    target_root: str,
    target_db_name: str,
    target_db_user: str,
    target_db_password: str,
    domains_json: str,
    php_version: str | None = None,
    runtime_adapter: str | None = None,
    runtime: str | None = None,
    image_ref: str | None = None,
    install_type: str | None = None,
    instance_uid: str | None = None,
    instance_code: str | None = None,
    registered_nginx_prepared: bool = False,
) -> dict[str, Any]:
    if not Path(target_root).is_absolute():
        raise RuntimeError("target root must be absolute")
    target = Path(target_root).resolve()
    domains = _json_domains(domains_json)
    if bool(instance_uid) != bool(instance_code):
        raise RuntimeError("instance_uid and instance_code must be supplied together by MCC")
    if instance_uid:
        validate_mcc_instance_uid(instance_uid)
        validate_instance_code(instance_code)

    if not instance_uid or not instance_code:
        raise RuntimeError("instance_uid and instance_code are required from MCC")
    marker = _migration_target_marker(target)
    try:
        staging = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError("migration target marker is unavailable") from exc
    if (not isinstance(staging, dict) or staging.get("schema") != "mcd-instance-migration-target-v1"
            or staging.get("state") != "in_progress" or staging.get("domains") != domains
            or staging.get("instance_uid") != instance_uid or staging.get("instance_code") != instance_code):
        raise RuntimeError("migration target binding does not match request")
    target_db = _target_db_from_direct_values(name=target_db_name, user=target_db_user, password=target_db_password)
    if runtime_adapter:
        result = run_runtime_adapter(
            runtime_adapter,
            operation="target-finalize",
            payload={
                "target_root": str(target),
                    "instance_uid": str(instance_uid or ""),
                    "instance_code": str(instance_code or ""),
                "target_db_name": target_db.name,
                "target_db_user": target_db.user,
                "target_db_password": target_db.password,
                "domains": domains,
                "runtime": str(runtime or "host").strip().lower() or "host",
                "image_ref": str(image_ref or ""),
                "install_type": str(install_type or "unknown"),
            },
            timeout_sec=1800,
        )
        if bool(result.get("ok")) and bool(result.get("catchup_ok", True)):
            write_instance_identity(target, instance_uid=instance_uid, instance_code=instance_code, primary_domain=domains[0])
            _mark_migration_target_prepared(target)
            result.update(phase="target_prepared", migration_complete=False,
                          dns_cutover_ready=True, tls_pending=True, source_certificate_used=False,
                          next_operation="target-issue-certificate")
        return result
    print("progress: 88 target web config")
    _patch_local_php_db(target, target_db)
    _patch_local_php_instance_paths(target)
    site = _external_write_nginx_vhost(
        root=target, domains=domains, php_version=php_version or "", cfg=config,
        **({"offline_only": True} if registered_nginx_prepared else {}),
    )
    _run_checked(["chown", "-R", "www-data:www-data", str(target)], timeout_sec=1800)
    print("progress: 94 target healthcheck")
    health = _target_healthcheck(target)
    write_instance_identity(target, instance_uid=instance_uid, instance_code=instance_code, primary_domain=domains[0])
    _mark_migration_target_prepared(target)
    result = {
        "schema": "mcd-instance-migration-result-v2",
        "phase": "target_prepared",
        "migration_complete": False,
        "dns_cutover_ready": True,
        "tls_pending": True,
        "source_certificate_used": False,
        "next_operation": "target-issue-certificate",
        "ok": True,
        "catchup_ok": True,
        "completed_at_utc": _utc_now(),
        "target_root": str(target),
                    "instance_uid": str(instance_uid or ""),
                    "instance_code": str(instance_code or ""),
        "domains": domains,
        "identity": identity_readback(target),
        "target_db_name": target_db.name,
        "target_db_user": target_db.user,
        "nginx_vhost": site,
        "healthcheck_tail": health,
        "instances": [],
    }
    return result


def _dump_source_into_target(
    cfg: AgentConfig,
    *,
    local_source_db: DBConfig,
    target_db: DBConfig,
    label: str,
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix=f"mcd-migrate-{label}-") as td:
        dump_dir = Path(td) / "dump"
        dump_dir.mkdir(parents=True, exist_ok=True)
        extra_args = [str(x).strip() for x in list(getattr(cfg, "backup_mydumper_extra_args", []) or []) if str(x).strip()]
        if not any(x in {"--rows", "-r", "--chunk-filesize", "-F"} or x.startswith(("--rows=", "-r=", "--chunk-filesize=", "-F=")) for x in extra_args):
            extra_args.append("--rows=500000")
        dump_cfg = replace(
            cfg,
            backup_method="mydumper",
            backup_mydumper_threads=max(8, int(getattr(cfg, "backup_mydumper_threads", 6) or 6)),
            backup_myloader_threads=max(8, int(getattr(cfg, "backup_myloader_threads", 6) or 6)),
            backup_mydumper_extra_args=extra_args,
        )
        _run_mydumper(dump_cfg, local_source_db, dump_dir)
        ok, msg, bytes_written = _verify_dump_dir(dump_dir)
        if not ok:
            raise RuntimeError(f"{label} dump verification failed: {msg}")
        _prepare_target_db(target_db)
        _run_myloader(dump_cfg, target_db, dump_dir)
        return {"label": label, "dump_bytes": int(bytes_written)}






def _nginx_web_root(root: Path) -> Path:
    for rel in ("docroot", "public"):
        candidate = root / rel
        if (candidate / "index.php").exists():
            return candidate
    return root






def _copy_letsencrypt(
    *,
    source_ssh_user: str,
    source_address: str,
    source_ssh_port: int,
    source_ssh_key_file: str,
) -> bool:
    rc, _out = _run(
        [
            *_ssh_base(
                source_ssh_user=source_ssh_user,
                source_address=source_address,
                source_ssh_port=source_ssh_port,
                source_ssh_key_file=source_ssh_key_file,
            ),
            "test",
            "-d",
            "/etc/letsencrypt",
        ],
        timeout_sec=20,
    )
    if rc != 0:
        return False
    Path("/etc/letsencrypt").mkdir(parents=True, exist_ok=True)
    _rsync_from_source(
        source_ssh_user=source_ssh_user,
        source_address=source_address,
        source_ssh_port=source_ssh_port,
        source_ssh_key_file=source_ssh_key_file,
        source_path="/etc/letsencrypt",
        target_path=Path("/etc/letsencrypt"),
        delete=False,
    )
    return True


def _console(root: Path) -> Path:
    p = root / "bin" / "console"
    if p.exists():
        return p
    raise RuntimeError(f"Mautic console not found: {p}")


def _target_healthcheck(root: Path) -> list[str]:
    lines: list[str] = []
    console = _console(root)
    for args in (
        ["sudo", "-u", "www-data", "php", str(console), "--version"],
        ["sudo", "-u", "www-data", "php", str(console), "cache:clear", "--env=prod"],
    ):
        out = _run_checked(args, timeout_sec=600)
        if out:
            lines.extend(out.splitlines()[:4])
    return lines[-8:]


def run_target_pull_migration(
    config: AgentConfig,
    *,
    source_address: str,
    source_ssh_user: str,
    source_ssh_port: int,
    source_ssh_key_file: str,
    source_root: str,
    target_root: str,
    domains_json: str,
    target_db_name: str | None = None,
    target_db_user: str | None = None,
    target_db_password: str | None = None,
    php_version: str | None = None,
) -> dict[str, Any]:
    """Reject the retired target-pull route before any local or remote action."""
    raise RuntimeError("migration_legacy_route_disabled: use the MCC instance-scoped-clean route")


def _du_bytes(path: Path) -> int:
    rc, out = _run(["du", "-sb", str(path)], timeout_sec=300)
    if rc == 0:
        first = (out.splitlines() or [""])[0].split()
        if first:
            try:
                return int(first[0])
            except Exception:
                pass
    total = 0
    for child in path.rglob("*"):
        try:
            if child.is_file() or child.is_symlink():
                total += int(child.lstat().st_size)
        except Exception:
            continue
    return total


def _df_payload(path: Path) -> dict[str, Any]:
    usage = shutil.disk_usage(path)
    out: dict[str, Any] = {
        "path": str(path),
        "total_bytes": int(usage.total),
        "used_bytes": int(usage.used),
        "free_bytes": int(usage.free),
        "used_pct": round((float(usage.used) / float(usage.total)) * 100.0, 2) if usage.total else 0.0,
        "mount": "",
        "device": "",
    }
    rc, raw = _run(["df", "-P", str(path)], timeout_sec=10)
    if rc == 0:
        lines = [x for x in raw.splitlines() if x.strip()]
        if len(lines) >= 2:
            cols = lines[-1].split()
            if len(cols) >= 6:
                out["device"] = cols[0]
                out["mount"] = cols[5]
    return out


def _version_tuple(raw: str) -> list[int]:
    nums = [int(x) for x in re.findall(r"\d+", str(raw or ""))[:3]]
    while len(nums) < 3:
        nums.append(0)
    return nums


def _database_probe(inst: MauticInstall) -> dict[str, Any]:
    if inst.db is None:
        return {"ok": False, "error": "instance DB is not configured"}
    db = MauticDB(inst.db)
    local = _is_local_db_host(inst.db.host)
    out: dict[str, Any] = {
        "ok": False,
        "host": inst.db.host,
        "port": int(inst.db.port or 3306),
        "name": inst.db.name,
        "table_prefix": inst.db.table_prefix,
        "local": local,
        "engine": "",
        "version": "",
        "version_comment": "",
        "version_tuple": [0, 0, 0],
        "size_bytes": 0,
        "log_bin": None,
        "binlog_format": "",
        "server_id": 0,
        "read_only": None,
        "super_read_only": None,
        "final_sync_supported": False,
        "catchup_supported": False,
        "catchup_blockers": [],
    }
    blockers: list[str] = []
    if not local:
        blockers.append("db_not_local")
    try:
        rows = db.fetch_rows(
            """
            SELECT
              VERSION() AS version,
              @@version_comment AS version_comment,
              @@global.log_bin AS log_bin,
              @@global.binlog_format AS binlog_format,
              @@global.server_id AS server_id,
              @@global.read_only AS read_only
            """,
            limit=1,
        )
        row = rows[0] if rows else {}
        version = str(row.get("version") or "")
        comment = str(row.get("version_comment") or "")
        engine = "mariadb" if "mariadb" in (version + " " + comment).lower() else "mysql"
        out.update(
            {
                "ok": True,
                "engine": engine,
                "version": version,
                "version_comment": comment,
                "version_tuple": _version_tuple(version),
                "log_bin": bool(_safe_int(row.get("log_bin"), 0)),
                "binlog_format": str(row.get("binlog_format") or ""),
                "server_id": _safe_int(row.get("server_id"), 0),
                "read_only": bool(_safe_int(row.get("read_only"), 0)),
            }
        )
    except Exception as exc:
        out["error"] = str(exc)
        blockers.append("db_probe_failed")

    try:
        rows = db.fetch_rows(
            """
            SELECT COALESCE(SUM(DATA_LENGTH + INDEX_LENGTH), 0) AS size_bytes
            FROM information_schema.TABLES
            WHERE TABLE_SCHEMA = DATABASE()
            """,
            limit=1,
        )
        out["size_bytes"] = _safe_int((rows[0] if rows else {}).get("size_bytes"), 0)
    except Exception as exc:
        out["size_error"] = str(exc)
        blockers.append("db_size_probe_failed")

    try:
        rows = db.fetch_rows("SELECT @@global.super_read_only AS super_read_only", limit=1)
        if rows:
            out["super_read_only"] = bool(_safe_int(rows[0].get("super_read_only"), 0))
    except Exception:
        out["super_read_only"] = None

    if out.get("ok"):
        if not bool(out.get("log_bin")):
            blockers.append("source_binlog_disabled")
        if _safe_int(out.get("server_id"), 0) <= 0:
            blockers.append("source_server_id_missing")
    out["final_sync_supported"] = bool(out.get("ok")) and local
    out["catchup_blockers"] = sorted(set(blockers))
    out["catchup_supported"] = not out["catchup_blockers"]
    return out


def _select_instance(instances: list[MauticInstall], selector: str | None, *, host_name: str = "") -> MauticInstall:
    token = str(selector or "").strip()
    if not token:
        if len(instances) == 1:
            return instances[0]
        raise RuntimeError("instance root/name is required when host has multiple instances")
    token_l = token.lower()
    for inst in instances:
        candidates = {
            str(inst.root or "").strip(),
            str(inst.instance_uid or "").strip(),
            str(inst.name or "").strip(),
            str(inst.primary_domain or "").strip(),
            *[str(x or "").strip() for x in list(inst.domains or [])],
        }
        if (token in candidates or token_l in {x.lower() for x in candidates if x}
                or instance_uid_matches(token, str(inst.instance_uid or ""), host_name)):
            return inst
    raise RuntimeError(f"instance not found: {token}")


def collect_source_probe(config: AgentConfig, selector: str | None = None) -> dict[str, Any]:
    inv = InstanceInventory(config.state_db_path)
    ensure_seeded(inv, config)
    instances = inv.list_instances()
    inst = _select_instance(instances, selector, host_name=_mcc_wire_host_name(config))
    root = Path(inst.root).resolve()
    if not root.exists() or not root.is_dir():
        raise RuntimeError(f"instance root is not a directory: {root}")

    files_bytes = _du_bytes(root)
    db_payload = _database_probe(inst)
    db_bytes = _safe_int(db_payload.get("size_bytes"), 0)
    descriptor = descriptor_for_root(str(root))
    runtime = str(inst.runtime or "host").strip().lower() or "host"
    install_type = str(inst.install_type or "unknown").strip().lower() or "unknown"
    profile = build_runtime_profile(
        runtime=runtime,
        install_type=install_type,
        capabilities=inst.runtime_capabilities,
    )
    payload: dict[str, Any] = {
        "schema": "mcd-instance-migration-source-probe-v1",
        "ok": True,
        "checked_at_utc": _utc_now(),
        "instance": {
            "instance_uid": inst.instance_uid,
            "name": inst.name,
            "root": str(root),
            "primary_domain": inst.primary_domain or "",
            "domains": list(inst.domains or []),
            "mautic_major": inst.mautic_major,
            "source": inst.source,
            "runtime": runtime,
            "install_type": install_type,
            "runtime_profile": profile.safe_dict(),
            "runtime_adapter": descriptor.migration_adapter if descriptor is not None else "",
            "image_ref": str(inst.runtime_image_ref or ""),
        },
        "files": {
            "bytes": files_bytes,
            "filesystem": _df_payload(root),
        },
        "database": db_payload,
        "requirements": {
            "estimated_source_bytes": int(files_bytes + db_bytes),
            "target_min_free_bytes": int(max(_MIN_TARGET_HEADROOM_BYTES, (files_bytes + db_bytes) * 1.35)),
            "same_database_engine_required": True,
            "same_major_database_version_recommended": True,
            "dns_cutover_requires_catchup_ok": True,
        },
        "readiness": collect_mautic_install_readiness(),
    }
    return payload


def format_source_probe_text(payload: dict[str, Any]) -> str:
    inst = payload.get("instance", {}) if isinstance(payload, dict) else {}
    files = payload.get("files", {}) if isinstance(payload, dict) else {}
    db = payload.get("database", {}) if isinstance(payload, dict) else {}
    req = payload.get("requirements", {}) if isinstance(payload, dict) else {}
    lines = [
        f"instance={inst.get('name', '-')}",
        f"root={inst.get('root', '-')}",
        f"files_bytes={files.get('bytes', 0)}",
        f"db_engine={db.get('engine', '-')}",
        f"db_version={db.get('version', '-')}",
        f"db_bytes={db.get('size_bytes', 0)}",
        f"catchup_supported={str(bool(db.get('catchup_supported'))).lower()}",
        f"catchup_blockers={','.join(list(db.get('catchup_blockers') or []))}",
        f"target_min_free_bytes={req.get('target_min_free_bytes', 0)}",
    ]
    return "\n".join(lines)


def format_source_probe_json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=True, indent=2)
