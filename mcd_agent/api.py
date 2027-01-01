"""Authenticated local MCD API.

This module is deliberately small at the transport boundary.  It exposes the
agent identity and typed read-only operations through HTTPS and delegates all
operation semantics to existing MCD helpers.  It never interprets shell,
argv, scripts, or arbitrary command strings.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import re
import secrets
import select
import sqlite3
import ssl
import threading
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Mapping
from urllib.parse import parse_qs, urlsplit
from urllib import error, request as http_request

from mcd_agent import __version__
from mcd_agent import admin_user, api_instance_scenarios, api_mautic_queue, api_plugin_queue, api_runtime_update, system_apt
from mcd_agent.custom_scripts import external_component_capability_projection, run_external_component_operation
from mcd_agent.enrollment import EnrollmentResult, _NoRedirect
from mcd_agent.host_identity import resolve_agent_identity
from mcd_agent.mcc_transport import mcc_request
from mcd_agent.operation_support import collect_operation_support
from mcd_agent.runtime_integrity import check_runtime_integrity


API_SCHEMA = "mcd-agent-api-v1"
ENROLLMENT_SCHEMA = "mcd-agent-enrollment-request-v1"
RECEIPT_SCHEMA = "mcd-agent-receipt-v1"
API_PREFIX = "/api/v1/agent"
MONITORING_PATH = API_PREFIX + "/monitoring/stream"
DEFAULT_BIND_HOST = "127.0.0.1"
DEFAULT_PORT = 18780
DEFAULT_MAX_BODY_BYTES = 1_048_576
TOKEN_HASH_BYTES = 64
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_BASE_OPERATIONS = {
    "backup-status",
    "health",
    "identity",
    "capabilities",
    "config-check",
    "discover",
    "external-plugin",
    "instances-list",
    "instances-rescan",
    "mautic-task",
    "operation-support",
}
_CONTROLLER_OPERATIONS = {api_runtime_update.OPERATION} | system_apt.OPERATIONS.keys()
_CONTROLLER_INSTANCE_OPERATIONS = {admin_user.RESET_OPERATION} | api_instance_scenarios.FIELDS.keys()
_CONTROLLER_ONLY_OPERATIONS = _CONTROLLER_OPERATIONS | _CONTROLLER_INSTANCE_OPERATIONS
_INSTANCE_OPERATIONS = {"mautic-task"} | api_plugin_queue.OPERATIONS | _CONTROLLER_INSTANCE_OPERATIONS
_SUPPORTED_OPERATIONS = _BASE_OPERATIONS | api_plugin_queue.OPERATIONS | _CONTROLLER_ONLY_OPERATIONS
_QUEUED_OPERATIONS = (api_plugin_queue.MUTATIONS.keys() | {"mautic-task"} | _CONTROLLER_OPERATIONS
                      | api_instance_scenarios.FIELDS.keys())


class APIError(ValueError):
    """A safe typed API failure."""

    def __init__(self, code: str, message: str | None = None, status: int = 400) -> None:
        super().__init__(message or code)
        self.code = code
        self.status = status


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def _json_digest(value: Any) -> str:
    return _sha256_text(_canonical_json(value))


def _as_text(value: Any, *, field: str, required: bool = True, max_length: int = 256) -> str:
    if not isinstance(value, str):
        if required:
            raise APIError("invalid_request", f"{field} must be a string")
        return ""
    result = value.strip()
    if required and not result:
        raise APIError("invalid_request", f"{field} is required")
    if len(result) > max_length:
        raise APIError("invalid_request", f"{field} is too long")
    return result


def _object(value: Any, *, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise APIError("invalid_request", f"{field} must be an object")
    return dict(value)


def _safe_identity(cfg: Any) -> dict[str, Any]:
    resolved = resolve_agent_identity(cfg)
    agent_id = str(getattr(cfg, "agent_id", "") or "").strip()
    host_uid = str(getattr(cfg, "host_uid", "") or "").strip()
    fallback_id = "mcd-agent-" + _sha256_text(str(resolved.get("effective_hostname") or "localhost"))[:24]
    if not agent_id:
        agent_id = host_uid or fallback_id
    if not host_uid:
        host_uid = agent_id
    return {
        "host_uid": host_uid,
        "agent_id": agent_id,
        "hostname": str(resolved.get("effective_hostname") or "localhost"),
        "configured_hostname": resolved.get("configured_host_name"),
        "mcc_host_name": resolved.get("effective_mcc_host_name") or None,
        "clone_detected": bool(resolved.get("clone_detected")),
        "config_sha256": str(getattr(cfg, "config_sha256", "") or "") or None,
        "config_schema_version": int(getattr(cfg, "config_schema_version", 0) or 0),
        "agent_version": __version__,
    }


class APICredentialStore:
    """Keep local registration state without holding SQLite files open between operations."""

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        self._lock = threading.RLock()
        self._closed = False
        self._uri = Path(self.path).absolute().as_uri() + "?mode=rw"
        with self._connection() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                self._initialize(conn)

    @staticmethod
    def _initialize(conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS api_credentials (
                token_hash TEXT PRIMARY KEY,
                host_uid TEXT NOT NULL,
                generation INTEGER NOT NULL,
                capabilities_json TEXT NOT NULL,
                issued_at REAL NOT NULL,
                revoked_at REAL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS enrollment_tokens (
                token_hash TEXT PRIMARY KEY,
                registration_id TEXT NOT NULL,
                host_uid TEXT NOT NULL,
                expires_at REAL NOT NULL,
                used_at REAL
            )
            """
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS api_registration (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                registration_id TEXT NOT NULL, host_uid TEXT NOT NULL,
                agent_id TEXT NOT NULL, generation INTEGER NOT NULL,
                api_url TEXT NOT NULL, mcc_origin TEXT NOT NULL,
                state_credential TEXT NOT NULL, sequence INTEGER NOT NULL,
                catalog_credential TEXT NOT NULL DEFAULT ''
            )"""
        )
        columns = {row[1] for row in conn.execute("PRAGMA table_info(api_registration)")}
        if "catalog_credential" not in columns:
            conn.execute("ALTER TABLE api_registration ADD COLUMN catalog_credential TEXT NOT NULL DEFAULT ''")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS api_operation_keys (
                generation INTEGER NOT NULL, idempotency_key TEXT NOT NULL,
                operation_id TEXT NOT NULL,
                PRIMARY KEY (generation, idempotency_key), UNIQUE (operation_id)
            )"""
        )

    @contextmanager
    def _connection(self, *, write: bool = False):
        with self._lock:
            if self._closed:
                raise sqlite3.ProgrammingError("API credential store is closed")
            with closing(sqlite3.connect(self._uri, uri=True, timeout=5.0)) as conn:
                if write:
                    with conn:
                        conn.execute("BEGIN IMMEDIATE")
                        yield conn
                else:
                    yield conn

    def close(self) -> None:
        with self._lock:
            self._closed = True

    @staticmethod
    def _hash(token: str) -> str:
        return _sha256_text(token)

    def stage_enrollment_token(
        self,
        *,
        token: str,
        registration_id: str,
        host_uid: str,
        expires_at: float,
    ) -> None:
        if len(token) < 24:
            raise ValueError("enrollment_token_too_short")
        with self._connection(write=True) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO enrollment_tokens(token_hash,registration_id,host_uid,expires_at,used_at) VALUES(?,?,?,?,NULL)",
                (self._hash(token), registration_id, host_uid, float(expires_at)),
            )

    def consume_enrollment_token(self, *, token: str, registration_id: str, host_uid: str) -> bool:
        now = time.time()
        with self._connection(write=True) as conn:
            row = conn.execute(
                "SELECT token_hash,registration_id,host_uid,expires_at,used_at FROM enrollment_tokens WHERE token_hash=?",
                (self._hash(token),),
            ).fetchone()
            if not row:
                return False
            if row[1] != registration_id or row[2] != host_uid or row[4] is not None or float(row[3]) <= now:
                return False
            conn.execute("UPDATE enrollment_tokens SET used_at=? WHERE token_hash=?", (now, row[0]))
            return True

    def issue_credential(self, *, host_uid: str, capabilities: list[str]) -> tuple[str, int]:
        token = secrets.token_urlsafe(48)
        with self._connection(write=True) as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(generation),0) FROM api_credentials WHERE host_uid=?",
                (host_uid,),
            ).fetchone()
            generation = int(row[0] or 0) + 1
            conn.execute(
                "UPDATE api_credentials SET revoked_at=? WHERE host_uid=? AND revoked_at IS NULL",
                (time.time(), host_uid),
            )
            conn.execute(
                "INSERT INTO api_credentials(token_hash,host_uid,generation,capabilities_json,issued_at,revoked_at) VALUES(?,?,?,?,?,NULL)",
                (self._hash(token), host_uid, generation, _canonical_json(sorted(set(capabilities))), time.time()),
            )
        return token, generation

    def check_registration_generation(self, host_uid: str, generation: int) -> None:
        with self._connection() as conn:
            self._check_generation(conn, host_uid, generation)

    @staticmethod
    def _check_generation(conn: sqlite3.Connection, host_uid: str, generation: int) -> None:
        row = conn.execute("SELECT host_uid,generation FROM api_registration WHERE singleton=1").fetchone()
        if row and row[0] != host_uid:
            raise ValueError("registration_host_mismatch")
        if row and int(row[1]) >= generation:
            raise ValueError("registration_generation_stale")

    def install_registration(self, result: EnrollmentResult, token: str) -> None:
        with self._connection(write=True) as conn:
            self._check_generation(conn, result.host_uid, result.generation)
            conn.execute("UPDATE api_credentials SET revoked_at=? WHERE revoked_at IS NULL", (time.time(),))
            conn.execute(
                "INSERT INTO api_credentials VALUES (?,?,?,?,?,NULL)",
                (self._hash(token), result.host_uid, result.generation,
                 _canonical_json(sorted(_SUPPORTED_OPERATIONS)), time.time()),
            )
            conn.execute(
                """INSERT OR REPLACE INTO api_registration (
                    singleton, registration_id, host_uid, agent_id, generation, api_url,
                    mcc_origin, state_credential, sequence, catalog_credential
                ) VALUES (1,?,?,?,?,?,?,?,0,?)""",
                (result.registration_id, result.host_uid, result.agent_id, result.generation,
                 result.api_url, result.mcc_origin, result.state_credential, result.catalog_credential),
            )

    def enable_registered_plugin_operations(
        self, *, host_uid: str, agent_id: str, generation: int, catalog_credential: str | None,
    ) -> str:
        with self._connection(write=True) as conn:
            registration = _read_registration_row(conn)
            if not registration or (host_uid, agent_id, generation) != (
                registration["host_uid"], registration["agent_id"], registration["generation"],
            ):
                raise APIError("registration_generation_mismatch", status=409)
            rows = conn.execute(
                """SELECT token_hash,capabilities_json FROM api_credentials
                   WHERE host_uid=? AND generation=? AND revoked_at IS NULL""", (host_uid, generation),
            ).fetchall()
            if len(rows) != 1:
                raise APIError("plugin_access_requires_registered_controller", status=403)
            token_hash, value = rows[0]
            scopes = set(json.loads(value))
            if not _BASE_OPERATIONS.issubset(scopes):
                raise APIError("plugin_access_requires_registered_controller", status=403)
            active_credential = registration.get("catalog_credential")
            if not active_credential:
                if not catalog_credential:
                    raise APIError("plugin_catalog_registration_unavailable", status=409)
                if (hmac.compare_digest(self._hash(catalog_credential), token_hash)
                        or hmac.compare_digest(catalog_credential, registration["state_credential"])):
                    raise APIError("plugin_catalog_credential_not_distinct", status=409)
                conn.execute("UPDATE api_registration SET catalog_credential=? WHERE singleton=1", (catalog_credential,))
                active_credential = catalog_credential
            if not api_plugin_queue.OPERATIONS.issubset(scopes):
                conn.execute(
                    "UPDATE api_credentials SET capabilities_json=? WHERE token_hash=?",
                    (_canonical_json(sorted(scopes | api_plugin_queue.OPERATIONS)), token_hash),
                )
            return self._hash(active_credential)

    def registration(self, *, next_sequence: bool = False) -> dict[str, Any] | None:
        with self._connection(write=next_sequence) as conn:
            if next_sequence:
                conn.execute("UPDATE api_registration SET sequence=sequence+1 WHERE singleton=1")
            return _read_registration_row(conn)

    def claim_operation_key(self, generation: int, key: str, operation_id: str) -> bool:
        with self._connection(write=True) as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO api_operation_keys VALUES (?,?,?)",
                (generation, key, operation_id),
            )
            return cur.rowcount == 1

    def authenticate(self, *, token: str, host_uid: str, capability: str | None = None) -> dict[str, Any] | None:
        if not token:
            return None
        with self._connection() as conn:
            row = conn.execute(
                "SELECT host_uid,generation,capabilities_json,issued_at FROM api_credentials WHERE token_hash=? AND revoked_at IS NULL",
                (self._hash(token),),
            ).fetchone()
        if not row or not hmac.compare_digest(str(row[0]), host_uid):
            return None
        try:
            capabilities = json.loads(row[2])
        except (TypeError, ValueError):
            return None
        if not isinstance(capabilities, list) or (capability and capability not in capabilities):
            return None
        return {
            "host_uid": str(row[0]),
            "generation": int(row[1]),
            "capabilities": sorted(str(item) for item in capabilities),
            "issued_at": float(row[3]),
        }


def _read_registration_row(conn: sqlite3.Connection) -> dict[str, Any] | None:
    cur = conn.execute("SELECT * FROM api_registration WHERE singleton=1")
    row = cur.fetchone()
    return dict(zip((field[0] for field in cur.description), row)) if row else None


def registration_for_state(
    state_db_path: str | Path | None, *, next_sequence: bool = False, include_capabilities: bool = False,
) -> dict[str, Any] | None:
    if not state_db_path:
        return None
    path = Path(state_db_path).resolve().parent / "mcd-api-auth.db"
    if not path.is_file():
        return None
    uri = path.as_uri() + ("?mode=rw" if next_sequence else "?mode=ro")
    with closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as conn, conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='api_registration'").fetchone():
            return None
        if next_sequence:
            conn.execute("UPDATE api_registration SET sequence=sequence+1 WHERE singleton=1")
        binding = _read_registration_row(conn)
        if binding and include_capabilities:
            credential = conn.execute(
                """SELECT capabilities_json FROM api_credentials
                   WHERE host_uid=? AND generation=? AND revoked_at IS NULL""",
                (binding["host_uid"], binding["generation"]),
            ).fetchone()
            try:
                scopes = json.loads(credential[0]) if credential else []
            except (TypeError, ValueError):
                scopes = []
            binding["capabilities"] = scopes if isinstance(scopes, list) and all(
                isinstance(item, str) for item in scopes
            ) else []
        return binding


def post_registration_message(
    registration: Mapping[str, Any], path: str, payload: Mapping[str, Any], *, timeout: float,
) -> tuple[bool, str]:
    ok, message, _result = _post_registration(registration, path, payload, timeout=timeout)
    return ok, message


def _post_registration(
    registration: Mapping[str, Any], path: str, payload: Mapping[str, Any],
    *, timeout: float, read_result: bool = False, max_result_bytes: int = 8192,
) -> tuple[bool, str, dict[str, Any]]:
    req = mcc_request(
        registration["mcc_origin"] + path, data=_canonical_json(payload).encode(),
        headers={"Authorization": f"Bearer {registration['state_credential']}",
                 "Content-Type": "application/json", "X-MCD-Agent-Version": __version__},
        method="POST",
    )
    try:
        with http_request.build_opener(_NoRedirect()).open(req, timeout=timeout) as response:
            result = {}
            if read_result:
                body = response.read(max_result_bytes + 1)
                result = json.loads(body) if len(body) <= max_result_bytes else None
                if not isinstance(result, dict):
                    return False, "mcc_response_invalid", {}
            return 200 <= response.status < 300, f"http_{response.status}", result
    except error.HTTPError as exc:
        exc.close()
        return False, f"http_{exc.code}", {}
    except (OSError, ValueError):
        return False, "mcc_transport_unavailable", {}


def registration_acme_hook(
    state_db_path: str | Path, *, action: str, domain: str, validation: str,
    propagation_timeout: int = 120,
) -> None:
    """Request DNS-01 for the registered API hostname through MCC."""
    registration = registration_for_state(state_db_path)
    if not registration:
        raise APIError("registration_incomplete")
    hostname = urlsplit(registration["api_url"]).hostname
    if domain != hostname or not re.fullmatch(r"[A-Za-z0-9_-]{43}", validation):
        raise APIError("acme_challenge_binding_invalid")
    if action not in {"present", "cleanup"}:
        raise APIError("acme_challenge_action_invalid")
    deadline = time.monotonic() + propagation_timeout
    command = action
    while True:
        ok, reason, result = _post_registration(
            registration, API_PREFIX + "/acme/registration-dns-01",
            {"operation": command, "validation": validation}, timeout=15, read_result=True,
        )
        if not ok or result.get("status") != "ok":
            raise APIError("acme_dns_request_failed", reason)
        if result.get("record_name") != f"_acme-challenge.{hostname}":
            raise APIError("acme_challenge_binding_invalid")
        if action == "cleanup":
            if result.get("provider_present") is not False:
                raise APIError("acme_dns_cleanup_unconfirmed")
            return
        if result.get("provider_present") is True and result.get("propagated") is True:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise APIError("acme_dns_propagation_timeout")
        time.sleep(min(2, remaining))
        command = "status"


class APIReceiptStore:
    """Atomic, durable JSON receipts for API operations."""

    def __init__(self, directory: str | Path, *, state_db_path: str | Path | None = None, cfg: Any = None) -> None:
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.state_db_path = Path(state_db_path) if state_db_path else None
        self.cfg = cfg

    def _path(self, operation_id: str) -> Path:
        return self.directory / f"{_sha256_text(operation_id)}.json"

    def get(self, operation_id: str) -> dict[str, Any] | None:
        path = self._path(operation_id)
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return None
        return value if isinstance(value, dict) else None

    def put(self, receipt: Mapping[str, Any]) -> None:
        operation_id = str(receipt.get("operation_id") or "")
        if not operation_id:
            raise ValueError("receipt_operation_id_missing")
        path = self._path(operation_id)
        tmp = path.with_name(path.name + f".{os.getpid()}.{secrets.token_hex(4)}.tmp")
        data = json.dumps(dict(receipt), ensure_ascii=True, sort_keys=True, indent=2) + "\n"
        with self._lock:
            with os.fdopen(os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w", encoding="utf-8") as file:
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
            os.replace(tmp, path)

    def deliver(self, registration: Mapping[str, Any], receipt: Mapping[str, Any]) -> None:
        if (receipt.get("status") not in {"succeeded", "failed", "cancelled", "blocked"}
                or receipt.get("generation") != registration["generation"]
                or receipt.get("host_uid") != registration["host_uid"]):
            return
        operation_id = str(receipt["operation_id"])
        if not _ID_RE.fullmatch(operation_id):
            return
        ack = self._path(operation_id).with_suffix(".ack")
        if ack.exists():
            return
        ack.with_suffix(".attempt").touch(mode=0o600)
        delivered, message = post_registration_message(
            registration, f"{API_PREFIX}/receipts/{operation_id}",
            receipt,
            timeout=5,
        )
        if delivered:
            ack.touch(mode=0o600)
        else:
            logging.warning("MCD terminal receipt delivery failed (operation_id=%s result=%s)",
                            operation_id, message)

    def observe_queue(self, receipt: dict[str, Any]) -> dict[str, Any]:
        operation = receipt.get("operation")
        if (self.state_db_path is None or operation not in _QUEUED_OPERATIONS
                or receipt.get("status") != "accepted"):
            return receipt
        row = api_mautic_queue.read_queue_row(self.state_db_path, api_mautic_queue.request_key(receipt), self.cfg)
        if row is None:
            return receipt
        status = row["status"]
        observed = dict(receipt)
        queue_result = {"queue_status": status}
        if operation == "mautic-task" or operation in api_instance_scenarios.FIELDS:
            queue_result.update(queue_request_id=row["id"], task_type=row["task_type"], entity_id=row["entity_id"])
            observed["result"] = queue_result
            if row["launched_at"] is not None:
                observed["started_at"] = datetime.fromtimestamp(
                    row["launched_at"], tz=timezone.utc,
                ).isoformat().replace("+00:00", "Z")
        if status in {"pending", "launched"}:
            observed["status"] = "queued" if status == "pending" else "running"
            return observed
        if not row["finished_at"]:
            return receipt
        terminal = {"done": "succeeded", "cancelled": "cancelled", "skipped": "blocked"}.get(status, "failed")
        result = {**observed, "status": terminal, "completed_at": datetime.fromtimestamp(
            row["finished_at"], tz=timezone.utc).isoformat().replace("+00:00", "Z")}
        result["result"] = queue_result
        if operation == "mautic-task" and status == "skipped":
            admission_reason = row.get("note")
            if admission_reason in {
                "instance_binding_changed",
                "passive_profile_user_dispatch_disabled",
                "manual_dependency_overlap_static_lanes",
                "manual_dependency_overlap_ordinary",
                "manual_dependency_overlap_static",
                "manual_static_claim_conflict",
            }:
                result["result"]["admission_reason"] = admission_reason
        if operation in api_plugin_queue.MUTATIONS:
            if status not in {"cancelled", "skipped"}:
                native, error_code = api_plugin_queue.terminal_result(self.state_db_path, receipt)
                if native is not None:
                    result["result"]["plugin_receipt"] = native
                if terminal == "succeeded" and (native is None or native.get("status") != "success"
                                                or native.get("rc") != 0):
                    result["status"] = terminal = "failed"
                if terminal == "failed":
                    result["error_code"] = error_code
        if operation == api_runtime_update.OPERATION:
            outcome = api_runtime_update.result(self.state_db_path, receipt["operation_id"])
            if outcome:
                result["result"] = outcome
                if status == "lost" and outcome["outcome"] in {"updated", "up_to_date", "disabled", "deferred"}:
                    # Activation can restart this monitor before it sees the
                    # updater's exit. The same operation's typed result is durable.
                    result["status"] = terminal = "succeeded"
            if (not outcome or outcome["outcome"] in {"failed", "rolled_back"}) and terminal == "succeeded":
                result["status"] = terminal = "failed"
            if terminal != "succeeded":
                result["error_code"] = "runtime_update_failed"
        if operation in system_apt.OPERATIONS:
            outcome = system_apt.result(self.state_db_path, receipt["operation_id"])
            if outcome is not None:
                result["result"] = outcome
                if status == "lost" and outcome.get("status") == "ok":
                    result["status"] = terminal = "succeeded"
            if not outcome or outcome.get("status") != "ok":
                if terminal == "succeeded":
                    result["status"] = terminal = "failed"
            if terminal == "failed":
                result["error_code"] = (outcome or {}).get("reason", "apt_operation_failed")
        if operation in api_instance_scenarios.FIELDS:
            outcome = api_instance_scenarios.result(self.cfg, receipt)
            if outcome:
                result["result"]["instance_scenario"] = outcome
                if outcome["status"] in {"succeeded", "no_update_available"} and status in {"done", "lost"}:
                    result["status"] = terminal = "succeeded"
                elif outcome["status"] == "blocked" or outcome.get("terminal_receipt", {}).get("status") == "blocked":
                    result["status"] = terminal = "blocked"
                else:
                    result["status"] = terminal = "failed"
            elif terminal == "succeeded":
                result["status"] = terminal = "failed"
            if terminal != "succeeded":
                result["error_code"] = (outcome or {}).get("reason", "instance_scenario_failed")
        if terminal != "succeeded" and "error_code" not in result:
            result["error_code"] = {
                "skipped": "mautic_task_admission_rejected", "lost": "mautic_task_process_lost",
                "timeout": "mautic_task_timeout", "cancelled": "mautic_task_cancelled",
            }.get(status, "mautic_task_failed")
        self.put(result)
        return result

    def retry_pending(self, registration: Mapping[str, Any], *, state_delivered: bool = True) -> None:
        def attempted_at(path: Path) -> float:
            try:
                return path.with_suffix(".attempt").stat().st_mtime
            except FileNotFoundError:
                return 0

        for path in sorted(self.directory.glob("*.json"), key=attempted_at):
            if path.with_suffix(".ack").exists():
                continue
            try:
                receipt = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if (isinstance(receipt, dict) and receipt.get("generation") == registration["generation"]
                    and receipt.get("host_uid") == registration["host_uid"]):
                try:
                    # The APT tile consumes fresh apt_state before its terminal receipt.
                    if not state_delivered and receipt.get("operation") in system_apt.OPERATIONS:
                        continue
                    receipt = self.observe_queue(receipt)
                except (OSError, sqlite3.Error, TypeError, ValueError, KeyError) as exc:
                    logging.warning("MCD terminal receipt readback failed (type=%s)", type(exc).__name__)
                    continue
                if receipt.get("status") in {"succeeded", "failed", "cancelled", "blocked"}:
                    self.deliver(registration, receipt)
                    # Bound network work per regular push.
                    return


@dataclass(frozen=True)
class APISettings:
    bind_host: str = DEFAULT_BIND_HOST
    port: int = DEFAULT_PORT
    tls_cert_file: str | None = None
    tls_key_file: str | None = None
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES


class MCDAPIService:
    """Route authenticated API requests to typed, existing MCD operations."""

    def __init__(
        self,
        cfg: Any,
        *,
        credentials: APICredentialStore | None = None,
        receipts: APIReceiptStore | None = None,
        health_provider: Callable[[], dict[str, Any]] | None = None,
        allow_fixture_enrollment: bool = False,
    ) -> None:
        self.cfg = cfg
        state_path = str(getattr(cfg, "state_db_path", "") or "")
        state_dir = Path(state_path).resolve().parent if state_path else Path("/tmp")
        self.credentials = credentials or APICredentialStore(state_dir / "mcd-api-auth.db")
        self.receipts = receipts or APIReceiptStore(state_dir / "mcd-api-receipts", state_db_path=state_path, cfg=cfg)
        self._submission_lock = threading.RLock()
        self._plugin_lock = threading.RLock()
        self.health_provider = health_provider
        self.local_identity = _safe_identity(cfg)
        self.allow_fixture_enrollment = allow_fixture_enrollment

    @property
    def identity(self) -> dict[str, Any]:
        registered = self.credentials.registration()
        if not registered:
            return self.local_identity
        return {**self.local_identity,
                **{name: registered[name] for name in ("host_uid", "agent_id", "generation", "registration_id")}}

    def _auth(self, headers: Mapping[str, str], capability: str | None = None) -> dict[str, Any]:
        raw = ""
        for key, value in headers.items():
            if str(key).lower() == "authorization":
                raw = str(value or "")
                break
        prefix, _, token = raw.partition(" ")
        if prefix.lower() != "bearer" or not token.strip():
            raise APIError("unauthorized", status=401)
        result = self.credentials.authenticate(token=token.strip(), host_uid=self.identity["host_uid"], capability=capability)
        if result is None:
            raise APIError("unauthorized", status=401)
        if self.identity["clone_detected"]:
            raise APIError("identity_mismatch", status=409)
        return result

    def _is_registered_controller(self, auth: Mapping[str, Any]) -> bool:
        registration = self.credentials.registration()
        return bool(
            registration
            and auth["generation"] == registration["generation"]
            and auth["host_uid"] == registration["host_uid"]
        )

    def _health(self) -> dict[str, Any]:
        if self.health_provider is not None:
            return dict(self.health_provider())
        install_dir = str(getattr(self.cfg, "mcd_install_dir", "/opt/mcd") or "/opt/mcd")
        try:
            integrity = check_runtime_integrity(install_dir=install_dir, strict=False)
        except Exception:
            integrity = {"status": "unavailable"}
        status = "ok" if integrity.get("status") == "ok" else "error"
        return {
            "schema": "mcd-agent-health-v1",
            "status": status,
            "version": __version__,
            "runtime_integrity": integrity,
            "identity": {"host_uid": self.identity["host_uid"]},
            "observed_at": _utc_now(),
        }

    def _capabilities(self) -> dict[str, Any]:
        mutating = {"instances-rescan", "external-plugin"} | _QUEUED_OPERATIONS | _CONTROLLER_INSTANCE_OPERATIONS
        operations_enabled = _SUPPORTED_OPERATIONS
        external = external_component_capability_projection(self.cfg, refresh=False, repair_cache=False)
        plugins = [{"identity": item["identity"], "operations": item["operations"]}
                   for item in external["capabilities"]
                   if item["descriptor"].get("descriptor_schema") == "mcd-external-plugin-v1"]
        if not plugins:
            operations_enabled = operations_enabled - {"external-plugin"}
        api_capabilities = api_mautic_queue.capability(self.cfg)
        registration = registration_for_state(self.cfg.state_db_path, include_capabilities=True)
        if api_runtime_update.available(self.cfg, registration):
            api_capabilities["host_operations"] = [api_runtime_update.OPERATION]
        else:
            operations_enabled = operations_enabled - {api_runtime_update.OPERATION}
        if system_apt.available(registration):
            api_capabilities.setdefault("host_operations", []).extend(system_apt.OPERATIONS)
        else:
            operations_enabled = operations_enabled - system_apt.OPERATIONS.keys()
        plugin_operations = api_plugin_queue.capabilities(self.cfg, registration)
        api_capabilities["plugin_operations"] = plugin_operations
        operations_enabled = (operations_enabled - api_plugin_queue.OPERATIONS) | set(plugin_operations)
        operations_enabled = (operations_enabled - api_instance_scenarios.FIELDS.keys()
                              | set(api_instance_scenarios.available_operations(self.cfg, registration)))
        if not registration:
            operations_enabled = operations_enabled - {admin_user.RESET_OPERATION}
        if not api_capabilities["mautic_tasks"]:
            operations_enabled = operations_enabled - {"mautic-task"}
        operations = [
            {"operation": name, "scope": ("instance" if name in _INSTANCE_OPERATIONS
                                         else "host_or_instance" if name == "operation-support" else "host"),
             "mutates_state": name in mutating,
             **({"tasks": api_capabilities["mautic_tasks"],
                 "run_all_tasks": api_capabilities["run_all_tasks"]} if name == "mautic-task" else {})}
            for name in sorted(operations_enabled)
        ]
        return {
            "schema": "mcd-agent-capabilities-v1",
            "contract_version": "1.0",
            "host_uid": self.identity["host_uid"],
            "agent_version": __version__,
            "operations": operations,
            "api_capabilities": api_capabilities,
            **({"external_plugins": plugins} if plugins else {}),
            "transport": {"api": API_SCHEMA, "tls_required_for_non_loopback": True},
            "observed_at": _utc_now(),
        }

    def _config_check(self) -> dict[str, Any]:
        return {
            "schema": "mcd-agent-config-check-v1",
            "status": "ok",
            "path": str(getattr(self.cfg, "config_file_path", "")),
            "schema_version": int(getattr(self.cfg, "config_schema_version", 0) or 0),
            "customized": bool(getattr(self.cfg, "config_customized", False)),
            "config_sha256": self.identity.get("config_sha256"),
        }

    def _execute_typed_operation(self, operation: str, value: Mapping[str, Any]) -> dict[str, Any]:
        if operation == "health":
            return self._health()
        if operation == "identity":
            return {"schema": "mcd-agent-identity-v1", "status": "ok", **self.identity}
        if operation == "capabilities":
            return self._capabilities()
        if operation == "config-check":
            return self._config_check()
        if operation == "external-plugin":
            identity = _as_text(value.get("identity"), field="identity", max_length=128)
            action = _as_text(value.get("action"), field="action", max_length=128)
            arguments = _object(value.get("arguments", {}), field="arguments")
            rc, output = run_external_component_operation(
                self.cfg, identity=identity, operation=action, operation_input=arguments, installed_only=True,
            )
            if rc:
                code = output if re.fullmatch(r"[a-z][a-z0-9_]{0,80}", output) else "external_plugin_failed"
                raise APIError(code, status=422)
            try:
                result = json.loads(output)
            except (TypeError, ValueError) as exc:
                raise APIError("external_plugin_result_invalid", status=502) from exc
            if not isinstance(result, dict):
                raise APIError("external_plugin_result_invalid", status=502)
            return result
        if operation == "discover":
            from mcd_agent.discovery import discover_mautic

            installs = discover_mautic(
                self.cfg.discovery_roots,
                self.cfg.exclude_path_contains,
                self.cfg.supported_mautic_majors,
                self.cfg.custom_instances,
            )
            return {
                "schema": "mcd-agent-discovery-v1",
                "status": "ok",
                "instances": [item.safe_dict() for item in installs],
                "observed_at": _utc_now(),
            }
        if operation == "instances-list":
            from mcd_agent.inventory import InstanceInventory

            inventory = InstanceInventory(self.cfg.state_db_path)
            try:
                rows = inventory.list_instances()
                return {
                    "schema": "mcd-agent-instances-v1",
                    "status": "ok",
                    "instances": [row.safe_dict() for row in rows],
                    "observed_at": _utc_now(),
                }
            finally:
                inventory.close()
        if operation == "instances-rescan":
            from mcd_agent.inventory import InstanceInventory
            from mcd_agent.state_push import push_state_now

            activate_verified = value.get("activate_verified_migrations", False)
            if not isinstance(activate_verified, bool):
                raise APIError("invalid_request", "activate_verified_migrations must be boolean")
            inventory = InstanceInventory(self.cfg.state_db_path)
            try:
                count = inventory.rescan(self.cfg, activate_verified_migrations=activate_verified)
            finally:
                inventory.close()
            try:
                pushed, push_message = push_state_now(self.cfg, include_signals=False)
            except Exception:
                pushed, push_message = False, "state_push_failed"
            return {
                "schema": "mcd-agent-instances-rescan-v1",
                "status": "ok",
                "count": int(count),
                "state_push_delivered": bool(pushed),
                "state_push_message": str(push_message or "")[:256],
                "observed_at": _utc_now(),
            }
        if operation == "backup-status":
            from mcd_agent.backup import backup_status

            root = value.get("root")
            if root is not None and not isinstance(root, str):
                raise APIError("invalid_request", "root must be a string")
            return {"schema": "mcd-agent-backup-status-v1", "status": "ok", "backup": backup_status(self.cfg, root)}
        if operation == "operation-support":
            instance_uid = value.get("instance_uid")
            expected_root = value.get("expected_root")
            expected_domain = value.get("expected_domain")
            for field_name, field_value in (("instance_uid", instance_uid), ("expected_root", expected_root), ("expected_domain", expected_domain)):
                if field_value is not None and not isinstance(field_value, str):
                    raise APIError("invalid_request", f"{field_name} must be a string")
            return collect_operation_support(
                self.cfg,
                operation=str(value.get("operation") or "").strip() or None,
                instance_uid=instance_uid,
                expected_root=expected_root,
                expected_domain=expected_domain,
            )
        raise APIError("unsupported_operation", status=422)

    def enrollment(self, body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
        request = _object(body, field="body")
        if request.get("schema") != ENROLLMENT_SCHEMA:
            raise APIError("enrollment_schema_invalid")
        registration_id = _as_text(request.get("registration_id"), field="registration_id")
        host_uid = _as_text(request.get("host_uid"), field="host_uid")
        nonce = _as_text(request.get("nonce"), field="nonce", max_length=512)
        bootstrap_token = _as_text(request.get("bootstrap_token"), field="bootstrap_token", max_length=512)
        if host_uid != self.identity["host_uid"]:
            raise APIError("identity_mismatch", status=409)
        if not self.credentials.consume_enrollment_token(token=bootstrap_token, registration_id=registration_id, host_uid=host_uid):
            raise APIError("enrollment_token_invalid", status=401)
        capabilities = sorted(_SUPPORTED_OPERATIONS)
        credential, generation = self.credentials.issue_credential(host_uid=host_uid, capabilities=capabilities)
        return 200, {
            "schema": "mcd-agent-enrollment-response-v1",
            "status": "enrolled",
            "registration_id": registration_id,
            "nonce": nonce,
            "identity": self.identity,
            "credential": credential,
            "generation": generation,
            "capabilities": capabilities,
            "issued_at": _utc_now(),
        }

    def operation(self, body: Mapping[str, Any], headers: Mapping[str, str]) -> tuple[int, dict[str, Any]]:
        operation = body.get("operation")
        if isinstance(operation, str) and operation in (_QUEUED_OPERATIONS | _CONTROLLER_INSTANCE_OPERATIONS):
            with self._submission_lock:
                return self._operation(body, headers)
        if body.get("operation") == "external-plugin":
            self._auth(headers, "external-plugin")
            with self._plugin_lock:
                return self._operation(body, headers)
        return self._operation(body, headers)

    def local_operation(self, body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
        if os.geteuid() != 0:
            raise APIError("local_operation_requires_root", status=403)
        with (self._plugin_lock if body.get("operation") == "external-plugin" else self._submission_lock):
            return self._operation(body, {}, local=True)

    def _operation(
        self, body: Mapping[str, Any], headers: Mapping[str, str], *, local: bool = False,
    ) -> tuple[int, dict[str, Any]]:
        request = _object(body, field="body")
        if not local:
            self._auth(headers)
        if request.get("schema") != "mcd-agent-operation-request-v1":
            raise APIError("operation_schema_invalid")
        if request.keys() - {"schema", "operation", "operation_id", "run_id", "idempotency_key",
                             "scope", "input", "artifact_pins"}:
            raise APIError("operation_schema_invalid")
        operation = _as_text(request.get("operation"), field="operation", max_length=128)
        if operation not in _SUPPORTED_OPERATIONS:
            raise APIError("unsupported_operation", status=422)
        if operation in _CONTROLLER_ONLY_OPERATIONS:
            error_code = {
                api_runtime_update.OPERATION: "runtime_update_requires_registered_controller",
                admin_user.RESET_OPERATION: "admin_reset_requires_registered_controller",
            }.get(operation, "instance_scenario_requires_registered_controller"
                  if operation in api_instance_scenarios.FIELDS else "apt_operation_requires_registered_controller")
            if local:
                raise APIError(error_code, status=403)
            auth = self._auth(headers)
            if not self._is_registered_controller(auth):
                raise APIError(error_code, status=403)
        else:
            auth = {"generation": 0} if local else self._auth(headers, operation)
        operation_id = _as_text(request.get("operation_id"), field="operation_id")
        if not _ID_RE.fullmatch(operation_id):
            raise APIError("operation_id_invalid")
        idempotency_key = _as_text(request.get("idempotency_key"), field="idempotency_key")
        if not _ID_RE.fullmatch(idempotency_key):
            raise APIError("idempotency_key_invalid")
        scope = _object(request.get("scope", {}), field="scope")
        if scope.keys() - {"host_uid", "instance_uid"} or (operation in system_apt.OPERATIONS and set(scope) != {"host_uid"}):
            raise APIError("operation_schema_invalid")
        if operation in _CONTROLLER_INSTANCE_OPERATIONS and set(scope) != {"host_uid", "instance_uid"}:
            raise APIError("operation_schema_invalid")
        scope_host = _as_text(scope.get("host_uid", self.identity["host_uid"]), field="scope.host_uid")
        if not hmac.compare_digest(scope_host, str(self.identity["host_uid"])):
            raise APIError("host_binding_mismatch", status=403)
        value = _object(request.get("input", {}), field="input")
        run_id = _as_text(request.get("run_id"), field="run_id", required=False) or operation_id
        request_hash = _json_digest({
            "schema": request.get("schema"),
            "operation": operation,
            "operation_id": operation_id,
            "run_id": run_id,
            "idempotency_key": idempotency_key,
            "scope": scope,
            "input": value,
            "artifact_pins": request.get("artifact_pins"),
        })
        existing = self.receipts.get(operation_id)
        if existing is not None:
            if existing.get("generation") != auth["generation"]:
                raise APIError("registration_generation_mismatch", status=403)
            if existing.get("request_sha256") != request_hash:
                raise APIError("operation_id_reuse_mismatch", status=409)
            observed = self.receipts.observe_queue(existing)
            if operation in _QUEUED_OPERATIONS and observed["status"] == "accepted":
                return self._submit_queued(observed, value, request.get("artifact_pins"))
            return (202 if observed["status"] in {"accepted", "queued", "running"} else 200), observed
        fields = {
            "operation-support": {"operation", "instance_uid", "expected_root", "expected_domain"},
            "mautic-task": {"task", "arguments"},
            admin_user.RESET_OPERATION: admin_user.RESET_FIELDS,
            **api_instance_scenarios.FIELDS,
            "external-plugin": {"identity", "action", "arguments"},
            "plugin-status": {"plugin_uid"},
            **{name: {"plugin_uid", "package_uid", "manifest_sha256", "plugin_package", "target_version", "selections"}
               for name in api_plugin_queue.MUTATIONS},
        }
        pins = request.get("artifact_pins")
        if (operation not in api_plugin_queue.MUTATIONS and pins not in (None, [])) or value.keys() - fields.get(operation, set()):
            raise APIError("operation_schema_invalid")
        if scope.get("instance_uid") is not None:
            if operation not in ({"operation-support"} | _INSTANCE_OPERATIONS):
                raise APIError("operation_schema_invalid")
            instance_uid = _as_text(scope["instance_uid"], field="scope.instance_uid")
            if value.get("instance_uid", instance_uid) != instance_uid:
                raise APIError("instance_binding_mismatch", status=403)
            if operation == "operation-support":
                value["instance_uid"] = instance_uid
        elif "instance_uid" in value or "expected_root" in value or "expected_domain" in value:
            raise APIError("operation_schema_invalid")
        if operation in _INSTANCE_OPERATIONS and scope.get("instance_uid") is None:
            raise APIError("operation_schema_invalid")
        if not self.credentials.claim_operation_key(auth["generation"], idempotency_key, operation_id):
            raise APIError("idempotency_key_already_claimed", status=409)
        now = _utc_now()
        receipt: dict[str, Any] = {
            "schema": RECEIPT_SCHEMA,
            "contract_version": "1.0",
            "status": "running",
            "operation_id": operation_id,
            "run_id": run_id,
            "host_uid": self.identity["host_uid"],
            "operation": operation,
            "idempotency_key": idempotency_key,
            "generation": auth["generation"],
            "request_sha256": request_hash,
            "accepted_at": now,
            "started_at": now,
        }
        if "instance_uid" in scope:
            receipt["instance_uid"] = scope["instance_uid"]
        if operation in _QUEUED_OPERATIONS:
            receipt["status"] = "accepted"
            receipt.pop("started_at")
            self.receipts.put(receipt)
            return self._submit_queued(receipt, value, pins)
        self.receipts.put(receipt)
        try:
            if operation == "plugin-status":
                try:
                    result = api_plugin_queue.local_status(self.cfg, receipt["instance_uid"], value)
                except ValueError as exc:
                    raise APIError(str(exc), status=422) from exc
            elif operation == admin_user.RESET_OPERATION:
                try:
                    reset = admin_user.reset_admin_password(
                        self.cfg, root=None, instance_uid=receipt["instance_uid"],
                        **{field: _as_text(value.get(field), field=field) for field in sorted(admin_user.RESET_FIELDS)},
                    )
                except admin_user.AdminResetRejected as exc:
                    raise APIError(str(exc), status=422) from exc
                result = {"action": reset["action"], "user_id": reset["user"]["id"]}
            else:
                result = self._execute_typed_operation(operation, value)
            receipt.update(status="succeeded", completed_at=_utc_now(), result=result)
            code = 200
        except APIError as exc:
            receipt.update(status="failed", completed_at=_utc_now(), error_code=exc.code)
            code = exc.status
        except Exception:
            receipt.update(status="failed", completed_at=_utc_now(), error_code="operation_failed")
            code = 500
        self.receipts.put(receipt)
        registration = self.credentials.registration()
        if registration and registration["generation"] == auth["generation"]:
            self.receipts.deliver(registration, receipt)
        return code, receipt

    def _submit_queued(self, receipt: dict[str, Any], value: dict[str, Any], pins: Any) -> tuple[int, dict[str, Any]]:
        try:
            if receipt["operation"] == "mautic-task":
                api_mautic_queue.enqueue(self.cfg, receipt["instance_uid"], value, api_mautic_queue.request_key(receipt))
            elif receipt["operation"] == api_runtime_update.OPERATION:
                api_runtime_update.enqueue(self.cfg, receipt, api_mautic_queue.request_key(receipt),
                                           self.credentials.registration())
            elif receipt["operation"] in system_apt.OPERATIONS:
                system_apt.enqueue(self.cfg, receipt, api_mautic_queue.request_key(receipt),
                                   self.credentials.registration())
            elif receipt["operation"] in api_instance_scenarios.FIELDS:
                api_instance_scenarios.enqueue(self.cfg, receipt, value, self.credentials.registration())
            else:
                registered = registration_for_state(self.cfg.state_db_path, include_capabilities=True)
                api_plugin_queue.enqueue(self.cfg, receipt, value, pins, registered)
        except ValueError as exc:
            code = str(exc)
            if not re.fullmatch(r"[a-z0-9_]{1,80}", code):
                code = "plugin_task_rejected" if receipt["operation"] in api_plugin_queue.MUTATIONS else "mautic_task_rejected"
            receipt.update(status="blocked", completed_at=_utc_now(), error_code=code)
            self.receipts.put(receipt)
            return 422, receipt
        except (OSError, sqlite3.Error):
            # The scheduler commit can have succeeded despite an interrupted local call.
            return 202, self.receipts.observe_queue(receipt)
        return 202, self.receipts.observe_queue(receipt)

    def _enable_plugin_access(self, body: dict[str, Any], headers: Mapping[str, str]) -> dict[str, Any]:
        auth = self._auth(headers)
        if not _BASE_OPERATIONS.issubset(auth["capabilities"]):
            raise APIError("plugin_access_requires_registered_controller", status=403)
        fields = {"schema", "host_uid", "agent_id", "generation"}
        if (not fields <= body.keys() or body.keys() - (fields | {"catalog_credential"})
                or body["schema"] != "mcd-agent-plugin-access-request-v1"
                or type(body["generation"]) is not int or body["generation"] < 1):
            raise APIError("plugin_access_request_invalid")
        catalog_credential = body.get("catalog_credential")
        if "catalog_credential" in body and (not isinstance(catalog_credential, str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", catalog_credential)):
            raise APIError("plugin_catalog_credential_invalid")
        host_uid = _as_text(body["host_uid"], field="host_uid")
        agent_id = _as_text(body["agent_id"], field="agent_id")
        if host_uid != auth["host_uid"] or body["generation"] != auth["generation"]:
            raise APIError("registration_generation_mismatch", status=409)
        digest = self.credentials.enable_registered_plugin_operations(
            host_uid=host_uid, agent_id=agent_id, generation=auth["generation"],
            catalog_credential=catalog_credential,
        )
        return {"schema": "mcd-agent-plugin-access-v1", "status": "enabled", "host_uid": host_uid,
                "agent_id": agent_id, "generation": auth["generation"],
                "operations": sorted(api_plugin_queue.OPERATIONS), "catalog_credential_sha256": digest}

    def monitoring_frame(self, uid: str, headers: Mapping[str, str]) -> dict[str, Any]:
        from mcd_agent.mautic_local_context import load_cached_install
        from mcd_agent.signals import collect_instance_monitor_signals

        auth = self._auth(headers, "identity")
        if not self._is_registered_controller(auth):
            raise APIError("registered_controller_required", status=403)
        try:
            install = load_cached_install(self.cfg, instance_uid=uid)
        except ValueError as exc:
            raise APIError("instance_not_found", status=404) from exc
        signals = collect_instance_monitor_signals(self.cfg, install.root)
        return {"schema": "mcd-instance-monitoring-v1", "host_uid": auth["host_uid"],
                "generation": auth["generation"], "instance_uid": install.instance_uid,
                "root": install.root, "signals": signals}

    def request(self, method: str, path: str, *, headers: Mapping[str, str] | None = None, body: Any = None) -> tuple[int, dict[str, Any]]:
        headers = headers or {}
        parsed = urlsplit(path)
        route = parsed.path.rstrip("/") or "/"
        if self.allow_fixture_enrollment and method.upper() == "POST" and route == API_PREFIX + "/enrollment":
            return self.enrollment(_object(body, field="body"))
        if method.upper() == "GET" and route in {
            API_PREFIX + "/health",
            API_PREFIX + "/identity",
            API_PREFIX + "/capabilities",
        }:
            self._auth(headers, route.rsplit("/", 1)[-1])
            if route.endswith("/health"):
                return 200, self._health()
            if route.endswith("/identity"):
                return 200, {"schema": "mcd-agent-identity-v1", "status": "ok", **self.identity}
            return 200, self._capabilities()
        if method.upper() == "POST" and route == API_PREFIX + "/plugin-access":
            return 200, self._enable_plugin_access(_object(body, field="body"), headers)
        if method.upper() == "POST" and route == API_PREFIX + "/operations":
            return self.operation(_object(body, field="body"), headers)
        match = re.fullmatch(re.escape(API_PREFIX) + r"/(?:operations|receipts)/([^/]+)", route)
        if method.upper() == "GET" and match:
            auth = self._auth(headers)
            operation_id = match.group(1)
            if not _ID_RE.fullmatch(operation_id):
                raise APIError("operation_id_invalid")
            receipt = self.receipts.get(operation_id)
            if receipt is None:
                raise APIError("receipt_not_found", status=404)
            operation = receipt.get("operation")
            if receipt.get("generation") != auth["generation"]:
                raise APIError("receipt_not_found", status=404)
            if operation not in auth["capabilities"] and not (
                operation in _CONTROLLER_ONLY_OPERATIONS and self._is_registered_controller(auth)
            ):
                raise APIError("receipt_not_found", status=404)
            return 200, self.receipts.observe_queue(receipt)
        raise APIError("route_not_found", status=404)


class _APIHandler(BaseHTTPRequestHandler):
    server: "MCDAPIServer"

    def log_message(self, _format: str, *_args: Any) -> None:  # pragma: no cover - avoid secret-bearing access logs
        return

    def _send(self, status: int, payload: Mapping[str, Any]) -> None:
        raw = json.dumps(dict(payload), ensure_ascii=True, sort_keys=True).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length < 0 or length > self.server.max_body_bytes:
            raise APIError("request_body_too_large", status=413)
        raw = self.rfile.read(length)
        try:
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise APIError("invalid_json") from None
        return _object(value, field="body")

    def _monitoring_stream(self, query: str) -> None:
        try:
            params = parse_qs(query, keep_blank_values=True, max_num_fields=1)
        except ValueError as exc:
            raise APIError("invalid_monitoring_scope") from exc
        values = params.get("instance_uid", [])
        if len(values) != 1:
            raise APIError("invalid_monitoring_scope")
        uid = _as_text(values[0], field="instance_uid")
        frame = self.server.service.monitoring_frame(uid, self.headers)
        self.close_connection = True
        self.connection.settimeout(8)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        previous = None
        binding = (frame["instance_uid"], frame["root"], frame["generation"])
        try:
            while True:
                # Elapsed time alone is not a task transition.
                signals = frame["signals"]
                details = signals["details"]
                comparable = (details["scheduler"], [(row["pid"], row["args"])
                                                     for row in details["php_console_recent"]])
                if comparable != previous:
                    self.wfile.write(("data: " + _canonical_json(frame) + "\n\n").encode())
                    previous = comparable
                else:
                    self.wfile.write(b": keepalive\n\n")
                self.wfile.flush()
                # A proxy can close the upstream socket between frames.
                if select.select([self.connection], [], [], 2)[0]:
                    return
                frame = self.server.service.monitoring_frame(uid, self.headers)
                if (frame["instance_uid"], frame["root"], frame["generation"]) != binding:
                    return
        except (OSError, APIError, sqlite3.Error, ValueError):
            return

    def _handle(self) -> None:
        try:
            path = urlsplit(self.path)
            if self.command == "GET" and path.path == MONITORING_PATH:
                self._monitoring_stream(path.query)
                return
            body = self._body() if self.command.upper() == "POST" else None
            status, payload = self.server.service.request(self.command, self.path, headers=self.headers, body=body)
        except APIError as exc:
            status, payload = exc.status, {
                "schema": API_SCHEMA,
                "status": "failed",
                "error_code": exc.code,
            }
        except Exception:
            status, payload = 500, {"schema": API_SCHEMA, "status": "failed", "error_code": "internal_error"}
        self._send(status, payload)

    do_GET = _handle
    do_POST = _handle


class MCDAPIServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], service: MCDAPIService, *, max_body_bytes: int = DEFAULT_MAX_BODY_BYTES) -> None:
        super().__init__(address, _APIHandler)
        self.service = service
        self.max_body_bytes = max(1024, int(max_body_bytes))


def serve(
    cfg: Any,
    *,
    bind_host: str = DEFAULT_BIND_HOST,
    port: int = DEFAULT_PORT,
    tls_cert_file: str | None = None,
    tls_key_file: str | None = None,
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
    state_config_path: str | None = None,
) -> None:
    if (tls_cert_file is None) != (tls_key_file is None):
        raise ValueError("api_tls_cert_and_key_required_together")
    if bind_host not in {"127.0.0.1", "::1", "localhost"} and not (tls_cert_file and tls_key_file):
        raise ValueError("api_tls_required_for_non_loopback")
    service = MCDAPIService(cfg)
    server = MCDAPIServer((bind_host, int(port)), service, max_body_bytes=max_body_bytes)
    if tls_cert_file and tls_key_file:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(tls_cert_file, tls_key_file)
        server.socket = context.wrap_socket(server.socket, server_side=True)
    state_stop = threading.Event()
    if state_config_path:
        from mcd_agent.communications import publish_registered_state

        threading.Thread(
            target=publish_registered_state, args=(state_config_path, state_stop),
            name="mcd-state-publisher", daemon=True,
        ).start()
    try:
        server.serve_forever()
    finally:
        state_stop.set()
        server.server_close()
        service.credentials.close()


def stage_enrollment_token(
    state_db_path: str | Path,
    *,
    token: str,
    registration_id: str,
    host_uid: str,
    ttl_sec: int = 900,
) -> dict[str, Any]:
    """Stage a one-time token without ever persisting the token itself."""
    store = APICredentialStore(Path(state_db_path).resolve().parent / "mcd-api-auth.db")
    try:
        store.stage_enrollment_token(token=token, registration_id=registration_id, host_uid=host_uid, expires_at=time.time() + max(1, int(ttl_sec)))
    finally:
        store.close()
    return {"status": "staged", "registration_id": registration_id, "host_uid": host_uid, "expires_in_sec": max(1, int(ttl_sec))}


def main(argv: list[str] | None = None) -> int:
    """Standalone API entrypoint; the installed service may use this directly."""
    from mcd_agent.config import load_config

    parser = argparse.ArgumentParser(description="MCD authenticated HTTPS API")
    parser.add_argument("--config", default=os.getenv("MCD_CONFIG", "/opt/mcd/etc/mcd.toml"))
    parser.add_argument("--bind", default=DEFAULT_BIND_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--tls-cert")
    parser.add_argument("--tls-key")
    parser.add_argument("--max-body-bytes", type=int, default=DEFAULT_MAX_BODY_BYTES)
    parser.add_argument("--publish-state", action="store_true")
    args = parser.parse_args(argv)
    try:
        cfg = load_config(args.config, allow_recover_from_mcc=False)
        serve(
            cfg,
            bind_host=args.bind,
            port=args.port,
            tls_cert_file=args.tls_cert,
            tls_key_file=args.tls_key,
            max_body_bytes=args.max_body_bytes,
            state_config_path=args.config if args.publish_state else None,
        )
    except (OSError, ValueError) as exc:
        print(json.dumps({"schema": API_SCHEMA, "status": "failed", "error_code": str(exc)}, ensure_ascii=True))
        return 1
    return 0
