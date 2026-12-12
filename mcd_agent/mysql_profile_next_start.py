"""Native 1.6 write/validate-only MySQL hardware profile application."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
from typing import Any

CAPABILITY = "mysql-profile-next-start-v1"
_MB = {"innodb_buffer_pool_size_mb", "innodb_redo_log_capacity_mb", "innodb_log_buffer_size_mb",
       "tmp_table_size_mb", "max_heap_table_size_mb", "max_allowed_packet_mb"}
_INTS = {"innodb_io_capacity", "innodb_io_capacity_max", "max_connections", "max_user_connections",
         "thread_cache_size", "table_open_cache", "table_definition_cache", "open_files_limit",
         "innodb_read_io_threads", "innodb_write_io_threads"}
_BOOLS = {"skip_name_resolve", "log_queries_not_using_indexes"}
_META = {"apply_mode", "engine", "engine_version", "dropin_filename", "scope", "profile_scope",
         "cluster_safe", "galera_safe", "pxc_safe", "allow_cluster_apply"}
_FORBIDDEN = {"innodb_flush_log_at_trx_commit", "innodb_flush_log_at_timeout", "sync_binlog", "log_bin"}
_DIRS = (Path("/etc/mysql/mysql.conf.d"), Path("/etc/mysql/mariadb.conf.d"),
         Path("/etc/mysql/conf.d"), Path("/etc/my.cnf.d"))
_HEADER = "# managed by mcd service profile (mysql hardware tuning)"


def _version(value: str) -> tuple[int, int, int] | None:
    match = re.search(r"(?<!\d)(\d+)\.(\d+)\.(\d+)", value)
    return tuple(map(int, match.groups())) if match else None


def _run(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, timeout=20, check=False)


def _server_facts() -> dict[str, Any]:
    binaries = {str(Path(path).resolve()) for name in ("mysqld", "mariadbd")
                if (path := shutil.which(name))}
    if len(binaries) != 1:
        raise ValueError("mysql_profile_server_binary_unavailable_or_ambiguous")
    binary = next(iter(binaries))
    proc = _run([binary, "--no-defaults", "--version"])
    text = (proc.stdout or "") + "\n" + (proc.stderr or "")
    version = _version(text)
    if proc.returncode != 0 or version is None:
        raise ValueError("mysql_profile_server_version_unavailable")
    lower = text.lower()
    engine = "mariadb" if "mariadb" in lower else "percona" if "percona" in lower else "mysql" if "mysql" in lower else ""
    if not engine:
        raise ValueError("mysql_profile_server_engine_unavailable")
    if ((engine in {"mysql", "percona"} and not (8, 0, 16) <= version < (9, 0, 0))
            or (engine == "mariadb" and not (10, 5, 0) <= version < (12, 0, 0))):
        raise ValueError("mysql_profile_config_validator_unavailable")
    return {"engine": engine, "engine_version": ".".join(map(str, version)), "binary": binary}


def collect_runtime_facts() -> dict[str, Any]:
    """Observe an unambiguous server binary, never substitute client versions."""
    from mcd_agent.hardware_profile import read_memory_kib
    server = _server_facts()
    memory = read_memory_kib()
    facts = {"engine": server["engine"], "engine_version": server["engine_version"],
             "storage_kind": "unknown", "cpu_count": os.cpu_count(),
             "ram_mb": memory // 1024 if memory > 0 else None}
    # Reuse the validator's read-only startup parser and its actual datadir.
    # Never substitute the root filesystem or a guessed database location.
    try:
        parsed = _run([server["binary"], "--verbose", "--help"])
        directories = {fields[1].strip() for line in (parsed.stdout or "").splitlines()
                       if len(fields := line.strip().split(None, 1)) == 2
                       and fields[0].replace("-", "_") == "datadir"}
        if parsed.returncode == 0 and len(directories) == 1:
            datadir = Path(next(iter(directories)))
            if datadir.is_absolute() and datadir.is_dir():
                space = os.statvfs(datadir)
                facts["datadir_free_mb"] = space.f_bavail * space.f_frsize // (1024 * 1024)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return facts


def _normalized(value: str) -> int | str:
    text = value.strip()
    if text.upper() in {"ON", "TRUE"}:
        return 1
    if text.upper() in {"OFF", "FALSE"}:
        return 0
    match = re.fullmatch(r"(\d+)([KMGT]?)", text, flags=re.I)
    if match:
        return int(match.group(1)) * (1024 ** ("KMGT".index(match.group(2).upper()) + 1) if match.group(2) else 1)
    return text.casefold()


def _render(profile: dict[str, Any], server: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    from mcd_agent.service_profiles import _build_mysql_override
    if _FORBIDDEN.intersection(profile):
        raise ValueError("mysql_profile_import_durability_not_allowed")
    if set(profile) - (_MB | _INTS | _BOOLS | _META | {"innodb_flush_method"}):
        raise ValueError("mysql_profile_field_unsupported")
    if profile.get("engine") != server["engine"] or _version(str(profile.get("engine_version") or "")) != _version(server["engine_version"]):
        raise ValueError("mysql_profile_engine_version_mismatch")
    for key in _MB | _INTS:
        if key in profile and (type(profile[key]) is not int or profile[key] <= 0 or profile[key] > 2**31 - 1):
            raise ValueError("mysql_profile_numeric_value_invalid")
    for key in _BOOLS:
        if key in profile and type(profile[key]) is not bool:
            raise ValueError("mysql_profile_boolean_value_invalid")
    for key in ("innodb_read_io_threads", "innodb_write_io_threads"):
        if key in profile and profile[key] > 64:
            raise ValueError("mysql_profile_io_threads_invalid")
    if "innodb_redo_log_capacity_mb" in profile and (server["engine"] == "mariadb" or _version(server["engine_version"]) < (8, 0, 30)):
        raise ValueError("mysql_profile_redo_capacity_unsupported")
    if "innodb_flush_method" in profile and profile["innodb_flush_method"] not in {"fsync", "O_DIRECT"}:
        raise ValueError("mysql_profile_flush_method_unsupported")
    content = _build_mysql_override(profile, engine=server["engine"])
    # Reuse legacy formatting without inventing values for omitted policy keys.
    supplied = {key[:-3] if key.endswith("_mb") else key for key in profile}
    content = "\n".join(line for line in content.splitlines()
                        if "=" not in line or line.split("=", 1)[0].strip() in supplied) + "\n"
    for key in ("innodb_read_io_threads", "innodb_write_io_threads", "innodb_flush_method"):
        if key in profile:
            content += f"{key} = {profile[key]}\n"
    if "innodb_log_buffer_size_mb" in profile:
        content += f"innodb_log_buffer_size = {profile['innodb_log_buffer_size_mb']}M\n"
    values = {}
    for line in content.splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, value = line.split("=", 1)
            values[key.strip()] = _normalized(value)
    return content, values


def _dropin(profile: dict[str, Any], engine: str) -> Path:
    raw = str(profile.get("dropin_filename") or "99-mcd-hw.cnf")
    name = Path(raw)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*\.cnf", name.name):
        raise ValueError("mysql_profile_dropin_invalid")
    directories = list(_DIRS)
    if engine == "mariadb":
        directories.sort(key=lambda path: "mariadb.conf.d" not in str(path))
    if name.is_absolute():
        if name.parent.resolve() not in {path.resolve() for path in directories}:
            raise ValueError("mysql_profile_dropin_invalid")
        selected = name
    elif name.name != raw:
        raise ValueError("mysql_profile_dropin_invalid")
    else:
        selected = next((path / raw for path in directories if path.is_dir()), None)
    if selected is None or not selected.parent.is_dir() or selected.is_symlink():
        raise ValueError("mysql_profile_dropin_unavailable")
    if selected.exists() and (not selected.is_file() or not selected.read_text(encoding="utf-8").startswith(_HEADER)):
        raise ValueError("mysql_profile_dropin_unowned")
    return selected


def _atomic_write(path: Path, data: bytes, metadata: os.stat_result | None) -> None:
    fd, temporary = tempfile.mkstemp(prefix=".mcd-mysql-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), stat.S_IMODE(metadata.st_mode) if metadata else 0o644)
            current = os.fstat(stream.fileno())
            if metadata is not None and (current.st_uid, current.st_gid) != (metadata.st_uid, metadata.st_gid):
                os.fchown(stream.fileno(), metadata.st_uid, metadata.st_gid)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _persisted_conflicts(server: dict[str, Any], parsed: dict[str, Any], values: dict[str, Any]) -> dict[str, Any]:
    if server["engine"] == "mariadb":
        return {"status": "not_applicable"}
    load = parsed.get("persisted_globals_load")
    if load == 0:
        return {"status": "disabled"}
    datadir = parsed.get("datadir")
    if load != 1 or not isinstance(datadir, str) or not Path(datadir).is_absolute():
        return {"status": "unverified", "reason": "mysql_profile_persisted_authority_unavailable"}
    path = Path(datadir) / "mysqld-auto.cnf"
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | os.O_NONBLOCK)
    except FileNotFoundError:
        return {"status": "absent", "file": str(path)}
    except OSError:
        return {"status": "unverified", "file": str(path), "reason": "mysql_profile_persisted_authority_unavailable"}
    try:
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > 1024 * 1024:
                raise ValueError("invalid persisted file")
            raw = stream.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise ValueError("oversized persisted file")
        data = json.loads(raw)
        if not isinstance(data, dict) or type(data.get("Version")) is not int or data["Version"] not in {1, 2}:
            raise ValueError("unknown persisted format")
        group_names = {"mysql_server", "mysql_server_static_options", "mysql_static_variables", "mysql_dynamic_variables"}
        groups = [data[key] for key in group_names if key in data]
        if not groups or any(not isinstance(group, dict) for group in groups):
            raise ValueError("unknown persisted groups")
        conflicts = set()
        for group in groups:
            pending = [group]
            while pending:
                for key, entry in pending.pop().items():
                    if key in group_names:
                        if not isinstance(entry, dict):
                            raise ValueError("invalid persisted subgroup")
                        pending.append(entry)
                        continue
                    normalized_key = key.lower().replace("-", "_")
                    if normalized_key not in values:
                        continue
                    if not isinstance(entry, dict) or not isinstance(entry.get("Value"), (str, int, float, bool)):
                        raise ValueError("invalid selected persisted value")
                    if _normalized(str(entry["Value"])) != values[normalized_key]:
                        conflicts.add(normalized_key)
        return {"status": "conflict" if conflicts else "clear", "file": str(path),
                "file_sha256": hashlib.sha256(raw).hexdigest(), "conflicting_keys": sorted(conflicts)}
    except (OSError, ValueError, UnicodeError, TypeError):
        return {"status": "unverified", "file": str(path), "reason": "mysql_profile_persisted_authority_unavailable"}


def _validate(server: dict[str, Any], values: dict[str, Any]) -> dict[str, Any]:
    binary = server["binary"]
    method = "mariadb_help_verbose" if server["engine"] == "mariadb" else "mysql_validate_config"
    # These options terminate after parsing; no ordinary server start occurs.
    if method == "mysql_validate_config":
        proc = _run([binary, "--validate-config"])
        if proc.returncode != 0:
            return {"status": "invalid", "method": method, "return_code": proc.returncode}
    proc = _run([binary, "--verbose", "--help"])
    if proc.returncode != 0:
        return {"status": "invalid", "method": method, "return_code": proc.returncode}
    parsed = {}
    for line in (proc.stdout or "").splitlines():
        fields = line.strip().split(None, 1)
        if len(fields) == 2:
            key = fields[0].replace("-", "_")
            if key in values or key in {"datadir", "persisted_globals_load"}:
                parsed[key] = _normalized(fields[1]) if key != "datadir" else fields[1].strip()
    # Detect missing includes, unsupported options and later overrides. Never
    # return raw help output; it can contain unrelated private configuration.
    conflicts = sorted(key for key, value in values.items() if key not in parsed or parsed[key] != value)
    persisted = _persisted_conflicts(server, parsed, values)
    valid = not conflicts and persisted["status"] in {"not_applicable", "disabled", "absent", "clear"}
    return {"status": "valid" if valid else "invalid", "method": method,
            "return_code": 0, "configured_values_match": not conflicts,
            "conflicting_keys": conflicts, "authority": "default_startup_option_files",
            "persisted": persisted}


def apply_next_start(cfg: Any, profile: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    from mcd_agent import service_profiles as sp
    result: dict[str, Any] = {
        "schema": "mcd-mysql-profile-apply-v1", "component": "mysql", "apply_mode": "next_start",
        "status": "error", "engine": None, "engine_version": None, "service_name": None,
        "desired": None, "pending": {"required": True, "reason": "configuration_not_written"},
        "effective": {"status": "unverified", "values": None, "observed_at": None, "proof": None},
        "validation": {"status": "not_run", "method": None, "return_code": None,
                       "scope": "startup option parsing; not full operational startup"},
        "runtime_changed": False, "sql_runtime_set": False, "reload_requested": False, "restart_requested": False,
        "changed_files": [],
    }
    path = None
    before = None
    metadata = None
    candidate = None
    attempted_write = False
    try:
        if os.geteuid() != 0:
            raise ValueError("mysql_profile_root_required")
        if profile.get("apply_mode") != "next_start":
            raise ValueError("mysql_profile_apply_mode_unsupported")
        cluster = sp._agent_cluster_mode(cfg) and sp._mysql_galera_config_detected()
        if cluster and not sp._mysql_profile_allows_cluster_apply(profile):
            result.update(status="skipped", reason="cluster_galera_mysql_profile_not_marked_safe")
            return result
        if cluster:
            profile = sp._sanitize_cluster_mysql_profile(profile)
        server = _server_facts()
        result.update(engine=server["engine"], engine_version=server["engine_version"], service_name=sp._detect_mysql_service_name())
        content, values = _render(profile, server)
        path = _dropin(profile, server["engine"])
        before = path.read_bytes() if path.exists() else None
        metadata = path.stat() if path.exists() else None
        candidate = content.encode("utf-8")
        result["desired"] = {"profile_sha256": hashlib.sha256(json.dumps(profile, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest(),
                             "config_sha256": hashlib.sha256(candidate).hexdigest(), "file": str(path), "values": values}
        if dry_run:
            result["status"] = "planned"
            return result
        attempted_write = before != candidate
        if attempted_write:
            _atomic_write(path, candidate, metadata)
            result["changed_files"] = [str(path)]
        result["validation"].update(_validate(server, values))
        if result["validation"]["status"] != "valid":
            raise ValueError("mysql_profile_config_validation_failed")
        result.update(status="pending", pending={"required": True, "reason": "awaiting_next_start"})
        return result
    except Exception as exc:
        # Bounded codes only; parser stdout/stderr and configuration stay private.
        result["reason"] = str(exc) if isinstance(exc, ValueError) and str(exc).startswith("mysql_profile_") else "mysql_profile_next_start_failed"
        if attempted_write and path is not None and candidate is not None:
            try:
                if path.read_bytes() != candidate:
                    raise ValueError("mysql_profile_rollback_conflict")
                if before is None:
                    path.unlink()
                else:
                    _atomic_write(path, before, metadata)
                result["rollback"] = {"status": "restored"}
                result["changed_files"] = []
            except Exception:
                result["rollback"] = {"status": "failed", "reason": "mysql_profile_rollback_conflict"}
        return result
