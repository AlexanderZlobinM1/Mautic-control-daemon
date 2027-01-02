"""Synchronize the operator-owned TOML through authenticated state reports."""

from contextlib import contextmanager
import fcntl
from functools import wraps
import hashlib
import json
import logging
import os
from pathlib import Path
import re
from sqlite3 import Error as SQLiteError
import stat
import tempfile
from urllib.parse import urlsplit

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

CAPABILITY = "registered-host-config-sync-v1"
SCHEMA = "mcc-host-config-sync-v1"
MAX_TOML_BYTES = 64 * 1024
DIGEST = re.compile(r"[0-9a-f]{64}")
_BINDING_FIELDS = ("registration_id", "host_uid", "agent_id", "generation")


def _hash(raw):
    return hashlib.sha256(raw).hexdigest()


def _digest(value):
    return isinstance(value, str) and DIGEST.fullmatch(value) is not None


def _document(cfg):
    from mcd_agent.config import resolve_mutable_config_path

    main = Path(cfg.config_file_path).absolute()
    path = resolve_mutable_config_path(str(main)).absolute()
    if path.is_symlink() or path.parent.resolve() != main.parent.resolve():
        raise ValueError("config_sync_unsafe_path")
    return path, "main" if path == main else "local_override"


def _file_bytes(path, maximum):
    if path.is_symlink() or not path.is_file():
        raise ValueError("config_sync_unsafe_file")
    with path.open("rb") as stream:
        raw = stream.read(maximum + 1)
    if len(raw) > maximum:
        raise ValueError("config_sync_size_exceeded")
    return raw


def _metadata_path(cfg):
    return Path(cfg.state_db_path).absolute().parent / "host-config-sync.json"


def _binding(registration, document_kind, path):
    return {**{field: registration[field] for field in _BINDING_FIELDS}, "kind": document_kind, "path": str(path)}


def _state(cfg, binding):
    try:
        state = json.loads(_file_bytes(_metadata_path(cfg), 4096))
    except (OSError, ValueError):
        return {}
    if isinstance(state, dict) and state.get("binding") == binding:
        return state
    return {}


def _atomic_write(path, data, previous=None):
    fd, pending = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            if previous is not None:
                if os.geteuid() == 0:
                    os.fchown(stream.fileno(), previous.st_uid, previous.st_gid)
                os.fchmod(stream.fileno(), stat.S_IMODE(previous.st_mode))
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(pending, path)
        dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    finally:
        Path(pending).unlink(missing_ok=True)


@contextmanager
def _lock(path):
    guard = path.with_name(f".{path.name}.config-write.lock")
    fd = os.open(guard, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as lock:
        info = os.fstat(lock.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError("config_sync_unsafe_lock")
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def lock_config_writer(writer):
    """Serialize built-in TOML edits with remote application."""
    @wraps(writer)
    def locked(config_path, *args, **kwargs):
        from mcd_agent.config import resolve_mutable_config_path

        path = resolve_mutable_config_path(config_path).resolve()
        if not path.is_file():
            return writer(config_path, *args, **kwargs)
        with _lock(path):
            return writer(config_path, *args, **kwargs)

    return locked


def _write_state(cfg, binding, base, *, upload=None, status):
    payload = {"binding": binding, "base_sha256": base, "upload_sha256": upload, "status": status}
    _atomic_write(_metadata_path(cfg), json.dumps(payload, sort_keys=True).encode())


def negotiated(cfg, registration):
    try:
        path, kind = _document(cfg)
        return bool(_state(cfg, _binding(registration, kind, path)))
    except (OSError, ValueError, KeyError):
        return False


def peer_negotiated(cfg):
    """Check the durable opt-in for this exact registration and editable file."""
    from mcd_agent.api import registration_for_state

    try:
        registration = registration_for_state(cfg.state_db_path)
        return bool(registration and negotiated(cfg, registration))
    except (OSError, SQLiteError, ValueError, RuntimeError, AttributeError):
        return False


def safe_legacy_token(config_path, state_db_path, url, token):
    """Do not carry a legacy credential to an edited URL after opt-in."""
    from types import SimpleNamespace
    from mcd_agent.api import registration_for_state

    if not token:
        return token
    cfg = SimpleNamespace(config_file_path=config_path, state_db_path=state_db_path)
    if not _metadata_path(cfg).is_file():
        return token
    try:
        registration = registration_for_state(state_db_path)
        if registration and negotiated(cfg, registration) and _origin(url) != _origin(registration["mcc_origin"]):
            return None
    except (OSError, SQLiteError, ValueError, RuntimeError, TypeError):
        return None
    return token


def prepare(cfg, registration):
    """Build a bounded metadata observation; add bytes only if requested."""
    try:
        path, kind = _document(cfg)
        raw = _file_bytes(path, MAX_TOML_BYTES)
        text = raw.decode("utf-8")
        tomllib.loads(text)
        state = _state(cfg, _binding(registration, kind, path))
    except (OSError, ValueError, KeyError):
        return None
    observed = _hash(raw)
    base = state.get("base_sha256")
    body = {"schema": SCHEMA, "kind": kind, "base_sha256": base if _digest(base) else None,
            "observed_sha256": observed}
    if observed == state.get("upload_sha256"):
        body["toml"] = text
    return body


def _origin(url):
    p = urlsplit(url or "")
    if p.scheme not in {"http", "https"} or not p.hostname or p.username or p.password:
        raise ValueError("config_sync_invalid_mcc_url")
    return p.scheme, p.hostname.lower(), p.port or (443 if p.scheme == "https" else 80)


def _validate(cfg, path, current, candidate, registration):
    from mcd_agent.config import _load_config_inner

    before = tomllib.loads(current.decode())
    after = tomllib.loads(candidate.decode())
    if before.get("include") != after.get("include"):
        raise ValueError("config_sync_include_layout_changed")
    loaded = _load_config_inner(cfg.config_file_path, validate_override=(path, candidate.decode(), cfg))
    if (loaded.state_db_path != cfg.state_db_path or loaded.agent_id != registration["agent_id"]
            or loaded.agent_id != cfg.agent_id):
        raise ValueError("config_sync_registration_binding_changed")
    if loaded.mcc_url:
        origin = _origin(loaded.mcc_url)
        if loaded.mcc_token and origin != _origin(registration["mcc_origin"]):
            raise ValueError("config_sync_legacy_credential_origin_mismatch")


def accept(cfg, registration, sent, reply):
    """Accept only a reply for the exact report and a still-current local file."""
    from mcd_agent.api import registration_for_state

    if not sent or not isinstance(reply, dict) or reply.get("duplicate") or reply.get("sequence") != registration["sequence"]:
        return
    response = reply.get("host_config_sync")
    if not isinstance(response, dict) or response.get("schema") != SCHEMA or response.get("kind") != sent["kind"]:
        return
    observed = sent["observed_sha256"]
    status = response.get("status")
    if (response.get("observed_sha256") != observed
            or status not in {"request_upload", "in_sync", "accept_local", "apply", "conflict", "invalid"}):
        return
    desired = response.get("desired_sha256")
    try:
        path, kind = _document(cfg)
        if kind != sent["kind"]:
            return
        binding = _binding(registration, kind, path)
        with _lock(path):
            current_reg = registration_for_state(cfg.state_db_path)
            if (not current_reg or _binding(current_reg, kind, path) != binding
                    or current_reg["mcc_origin"] != registration["mcc_origin"]
                    or current_reg["sequence"] != registration["sequence"]):
                return
            current = _file_bytes(path, MAX_TOML_BYTES)
            if _hash(current) != observed:
                return
            base = _state(cfg, binding).get("base_sha256")
            if base != sent.get("base_sha256"):
                return
            if status in {"conflict", "invalid", "request_upload"}:
                _write_state(cfg, binding, base, upload=observed if status == "request_upload" else None, status=status)
                return
            if status in {"in_sync", "accept_local"}:
                if desired == observed:
                    _write_state(cfg, binding, observed, status=status)
                return
            text = response.get("toml")
            if not isinstance(text, str) or not _digest(desired):
                return
            candidate = text.encode("utf-8")
            if len(candidate) > MAX_TOML_BYTES or _hash(candidate) != desired:
                return
            _validate(cfg, path, current, candidate, registration)
            if _document(cfg) != (path, kind) or _file_bytes(path, MAX_TOML_BYTES) != current:
                return
            _atomic_write(path, candidate, path.stat())
            if _hash(_file_bytes(path, MAX_TOML_BYTES)) == desired:
                _write_state(cfg, binding, desired, status=status)
    except (OSError, SQLiteError, ValueError, RuntimeError, TypeError, KeyError) as exc:
        logging.warning("MCD host configuration sync failed (type=%s)", type(exc).__name__)
