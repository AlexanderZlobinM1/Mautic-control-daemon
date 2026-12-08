"""Startup-only, bounded recovery of the agent's disposable SQLite state.

No task intent is read from quarantine. Active Mautic processes remain owned by
normal process discovery, independently of the replaced local database.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable

from mcd_agent.state_db import state_db_access_lease

SCHEMA = "mcd-state-db-recovery-v1"
ATTEMPTS = 3
RETRY_WAIT_SEC = 60.0


class RecoveryDeferred(RuntimeError):
    def __init__(self, reason: str, *, attempts: int = 0):
        super().__init__(reason)
        self.reason = reason
        self.attempts = attempts


def receipt_path(path: str | Path) -> Path:
    return Path(str(path) + ".recovery.json")


def _atomic_json(path: Path, payload: dict) -> None:
    fd, temporary = tempfile.mkstemp(prefix="." + path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        descriptor = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        Path(temporary).unlink(missing_ok=True)


def read_receipt(path: str | Path) -> dict | None:
    try:
        result = json.loads(receipt_path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (ValueError, TypeError) as exc:
        raise RecoveryDeferred("state_recovery_receipt_invalid") from exc
    if not isinstance(result, dict) or result.get("schema") != SCHEMA or result.get("database_path") != str(Path(path).absolute()):
        raise RecoveryDeferred("state_recovery_receipt_invalid")
    files = result.get("files")
    if not isinstance(files, list) or not 1 <= len(files) <= 3:
        raise RecoveryDeferred("state_recovery_receipt_invalid")
    expected = {str(Path(str(path) + suffix).absolute()) for suffix in ("", "-wal", "-shm")}
    seen = set()
    for member in files:
        if not isinstance(member, dict):
            raise RecoveryDeferred("state_recovery_receipt_invalid")
        original = str(member.get("original_path", ""))
        target = Path(str(member.get("quarantine_path", "")))
        if (original not in expected or original in seen or target.name != Path(original).name
            or target.parent.parent.resolve() != Path(path).parent.resolve()
            or not target.parent.name.startswith(Path(path).name + ".quarantine-")
            or target.parent.is_symlink() or target.is_symlink()
            or not re.fullmatch(r"[0-9a-f]{64}", str(member.get("sha256", "")))):
            raise RecoveryDeferred("state_recovery_receipt_invalid")
        seen.add(original)
    if str(Path(path).absolute()) not in seen:
        raise RecoveryDeferred("state_recovery_receipt_invalid")
    return result


def update_receipt(path: str | Path, **fields) -> dict:
    current = read_receipt(path)
    if current is None:
        raise RecoveryDeferred("state_recovery_receipt_missing")
    current.update(fields, updated_at=time.time())
    _atomic_json(receipt_path(path), current)
    return current


def runtime_sync_pending(path: str | Path) -> bool:
    receipt = read_receipt(path)
    return bool(receipt and receipt.get("phase") == "runtime_sync_pending")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _check(path: Path) -> None:
    if not path.exists():
        return
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1.0)
    try:
        conn.execute("PRAGMA busy_timeout=1000")
        result = conn.execute("PRAGMA quick_check(1)").fetchone()
        if not result or result[0] != "ok":
            raise sqlite3.DatabaseError("database disk image is malformed")
    finally:
        conn.close()


def _corruption(exc: BaseException) -> bool:
    if not isinstance(exc, sqlite3.DatabaseError):
        return False
    code = getattr(exc, "sqlite_errorcode", 0) or 0
    return (code & 255) in {getattr(sqlite3, "SQLITE_CORRUPT", 11), getattr(sqlite3, "SQLITE_NOTADB", 26)} or any(
        phrase in str(exc).lower() for phrase in ("database disk image is malformed", "file is not a database")
    )


def _other_open_handles(paths: list[Path]) -> bool:
    """Also protect pre-lease runtime versions that may still have the DB open."""
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return False
    identities = {(s.st_dev, s.st_ino) for path in paths if path.exists() for s in [path.stat()]}
    for proc in proc_root.iterdir():
        if not proc.name.isdigit() or int(proc.name) == os.getpid():
            continue
        try:
            descriptors = list((proc / "fd").iterdir())
        except OSError:
            continue
        for descriptor in descriptors:
            try:
                s = descriptor.stat()
                if (s.st_dev, s.st_ino) in identities:
                    return True
            except OSError:
                continue
    return False


def _identity(path: Path) -> tuple:
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _reset(path: Path, initialize: Callable[[Path], None], pending: dict | None, expected_identity=None) -> dict:
    try:
        lease = state_db_access_lease(path, exclusive=True, blocking=False)
    except BlockingIOError as exc:
        raise RecoveryDeferred("state_database_in_use", attempts=ATTEMPTS) from exc
    try:
        # Another startup may have completed recovery while our checks ran.
        previous = read_receipt(path)
        if pending is None and (not path.exists() or _identity(path) != expected_identity):
            raise RecoveryDeferred("state_database_changed", attempts=ATTEMPTS)
        if path.is_symlink():
            raise RecoveryDeferred("state_recovery_symlink_forbidden", attempts=ATTEMPTS)
        members = [Path(str(path) + suffix) for suffix in ("", "-wal", "-shm")]
        if _other_open_handles(members):
            raise RecoveryDeferred("state_database_in_use", attempts=ATTEMPTS)
        if pending is None:
            directory = Path(tempfile.mkdtemp(prefix=path.name + ".quarantine-", dir=path.parent))
            os.chmod(directory, 0o700)
            files = []
            for source in members:
                if not source.exists():
                    continue
                if source.is_symlink() or not source.is_file():
                    raise RecoveryDeferred("state_recovery_member_invalid", attempts=ATTEMPTS)
                before = source.stat()
                digest = _sha256(source)
                after = source.stat()
                if (before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_ino, after.st_size, after.st_mtime_ns):
                    raise RecoveryDeferred("state_database_changed", attempts=ATTEMPTS)
                files.append({"original_path": str(source.absolute()), "quarantine_path": str(directory / source.name),
                              "sha256": digest, "size": before.st_size,
                              "uid": before.st_uid, "gid": before.st_gid})
            pending = dict(schema=SCHEMA, database_path=str(path.absolute()), status="recovering",
                           phase="quarantining", attempts=ATTEMPTS, files=files,
                           started_at=time.time(), updated_at=time.time(), temporary_state_restored=False,
                           replayed_tasks=0, trigger="sqlite_corruption_confirmed")
            # Keep each incident's hash/path evidence independently of the
            # mutable current-phase receipt, including a later corruption.
            _atomic_json(directory / "recovery-evidence.json", pending)
            _atomic_json(receipt_path(path), pending)
        if pending["phase"] == "quarantining":
            for member in pending["files"]:
                source, target = Path(member["original_path"]), Path(member["quarantine_path"])
                if not target.exists():
                    if not source.exists() or _sha256(source) != member["sha256"]:
                        raise RecoveryDeferred("state_quarantine_identity_changed", attempts=ATTEMPTS)
                    os.replace(source, target)
                if _sha256(target) != member["sha256"]:
                    raise RecoveryDeferred("state_quarantine_hash_mismatch", attempts=ATTEMPTS)
                descriptor = os.open(target.parent, os.O_RDONLY)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
            pending = update_receipt(path, phase="creating")
        if path.exists():
            expected = pending.get("fresh_database_sha256")
            if not expected or _sha256(path) != expected:
                raise RecoveryDeferred("state_recovery_generation_changed", attempts=ATTEMPTS)
            _check(path)
        else:
            fd, temporary = tempfile.mkstemp(prefix="." + path.name + ".fresh-", dir=path.parent)
            os.close(fd)
            staged = Path(temporary)
            try:
                initialize(staged)
                # The initializer must close all native stores before handoff.
                conn = sqlite3.connect(staged)
                try:
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    conn.execute("PRAGMA journal_mode=DELETE")
                finally:
                    conn.close()
                _check(staged)
                os.chmod(staged, 0o600)
                original = next(row for row in pending["files"] if row["original_path"] == str(path))
                if os.geteuid() == 0 and "uid" in original and "gid" in original:
                    os.chown(staged, original["uid"], original["gid"])
                with staged.open("rb") as stream:
                    os.fsync(stream.fileno())
                pending = update_receipt(path, fresh_database_sha256=_sha256(staged))
                os.replace(staged, path)
            finally:
                for suffix in ("", "-wal", "-shm", ".access.lock"):
                    Path(str(staged) + suffix).unlink(missing_ok=True)
        result = update_receipt(path, status="reset", phase="runtime_sync_pending")
        logging.warning("MCD state recovery: %s", json.dumps(result, sort_keys=True))
        return result
    finally:
        if lease is not None:
            lease.close()


def prepare_state_database(path: str | Path, initialize: Callable[[Path], None], *,
                           sleep: Callable[[float], None] = time.sleep, allow_reset: bool = True) -> dict | None:
    """Three failed checks permit reset only for confirmed SQLite corruption."""
    path = Path(path).absolute()
    pending = read_receipt(path)
    if pending and pending.get("phase") in {"quarantining", "creating"}:
        if not allow_reset:
            raise RecoveryDeferred("state_recovery_backend_not_sqlite", attempts=ATTEMPTS)
        return _reset(path, initialize, pending)
    last = None
    failed_identity = None
    for attempt in range(ATTEMPTS):
        before = None
        try:
            before = _identity(path) if path.exists() else None
            _check(path)
            return pending if pending and pending.get("phase") == "runtime_sync_pending" else None
        except (sqlite3.Error, OSError) as exc:
            last = exc
            if path.exists() and _identity(path) == before:
                failed_identity = before
            else:
                raise RecoveryDeferred("state_database_changed", attempts=attempt + 1) from exc
            if attempt + 1 < ATTEMPTS:
                sleep(0.1 * (attempt + 1))
    if not _corruption(last):
        raise RecoveryDeferred("state_database_unavailable", attempts=ATTEMPTS) from last
    if not allow_reset:
        raise RecoveryDeferred("state_recovery_backend_not_sqlite", attempts=ATTEMPTS)
    return _reset(path, initialize, None, failed_identity)


def wait_for_state_database(path: str | Path, initialize: Callable[[Path], None], *,
                            stop_event: threading.Event | None = None, single_cycle: bool = False,
                            allow_reset: bool = True) -> dict | None:
    """Keep the supervisor alive without scheduling if recovery is deferred."""
    stop = stop_event if stop_event is not None else threading.Event()
    while not stop.is_set():
        try:
            return prepare_state_database(path, initialize, allow_reset=allow_reset)
        except (RecoveryDeferred, sqlite3.Error, OSError) as exc:
            receipt = dict(schema=SCHEMA, status="waiting", phase="database_recovery",
                           reason=getattr(exc, "reason", "state_recovery_io_failed"),
                           attempts=getattr(exc, "attempts", ATTEMPTS), retry_after_sec=RETRY_WAIT_SEC,
                           error_type=type(exc).__name__, errno=getattr(exc, "errno", None),
                           sqlite_errorcode=getattr(exc, "sqlite_errorcode", None))
            logging.error("MCD state recovery: %s", json.dumps(receipt, sort_keys=True))
            if single_cycle:
                raise RecoveryDeferred(receipt["reason"], attempts=receipt["attempts"]) from exc
            stop.wait(RETRY_WAIT_SEC)
    raise RecoveryDeferred("state_recovery_stopped")
