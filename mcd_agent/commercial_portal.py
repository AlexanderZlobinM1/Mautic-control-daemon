"""MCD-owned SalesSnap Portal commercial transport boundary (contract v1)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import json
import os
from pathlib import Path
import sqlite3
import socket
import ssl
import platform
import re
import time
from datetime import datetime, timezone
from typing import Any, Mapping
from urllib import request
from urllib.parse import quote, urlsplit, urlunsplit
from urllib.error import HTTPError, URLError

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from mcd_agent import __version__
from mcd_agent.portal_identity import channel_binding, identity_coordinate, dns_identity
from mcd_agent.state_db import connect_state_db

CONTRACT = "com.sales-snap.portal-commercial/1.0"
CONTRACT_VERSION = "1.0"
SELF_HOSTED_MCD_JOB_SCHEMA = "portal-self-hosted-mcd-job-v2"
SELF_HOSTED_MCD_STAGE_RECEIPT_SCHEMA = "mcd-self-hosted-stage-receipt-v2"
SELF_HOSTED_MCD_TERMINAL_RECEIPT_SCHEMA = "mcd-self-hosted-terminal-receipt-v2"
SELF_HOSTED_MCD_LEGACY_CONTRACT_VERSION = "2.0"
SELF_HOSTED_MCD_CONTRACT_VERSION = "2.1"
SELF_HOSTED_MCD_CONTRACT_VERSIONS = frozenset({SELF_HOSTED_MCD_LEGACY_CONTRACT_VERSION, SELF_HOSTED_MCD_CONTRACT_VERSION})
SELF_HOSTED_MCD_STAGE_IDS = frozenset({"scenario_dispatch", "execution"})
SELF_HOSTED_MCD_STAGE_STATUSES = frozenset({"queued", "running", "waiting", "succeeded", "failed"})
SELF_HOSTED_MCD_TERMINAL_STATUSES = frozenset({"succeeded", "failed"})
SELF_HOSTED_MCD_ROLLBACK_STATUSES = frozenset({"not_attempted", "succeeded", "failed"})
SELF_HOSTED_MCD_SCENARIO_STAGES = (
    ("base_packages", "ensure_supported_base_packages"),
    ("database_cache", "provision_database_and_cache"),
    ("web_stack", "configure_web_and_vhost"),
    ("mautic", "composer_install_current_mautic"),
)
PORTAL_MCD_ADOPT_CONTRACT_VERSION = "1.0"
PORTAL_MCD_POLL_REQUEST_SCHEMA = "portal-mcd-poll-request-v1"
PORTAL_MCD_POLL_RESPONSE_SCHEMA = "portal-mcd-poll-response-v1"
PORTAL_MCD_MAX_LONG_POLL_MS = 30_000
PORTAL_MCD_MAX_BACKOFF_MS = 300_000
STANDALONE_SETTINGS_SNAPSHOT_SCHEMA = "mcd-standalone-settings-snapshot-v1"
INVENTORY_STATE_SCHEMA = "mcd-commercial-inventory-state-v1"
INVENTORY_VOLATILE_FIELDS = frozenset({"request_id", "observed_at"})
MCC_ARTIFACT_SIGNATURE_DOMAIN = b"com.sales-snap.portal-mcc/artifact-signature/1.0\n"
PORTAL_ARTIFACT_SIGNATURE_DOMAIN = b"com.sales-snap.portal/artifact-signature/1.0\n"
PORTAL_ARTIFACT_TRUST_SCHEMA = "portal-artifact-trust-v1"
PORTAL_ARTIFACT_TRUST_UPDATE_SCHEMA = "portal-mcd-artifact-trust-update-v1"
PORTAL_ARTIFACT_TRUST_CONTRACT_VERSION = "1.0"
PORTAL_ARTIFACT_TRUST_DOMAIN = "portal_self_host_scenario_artifact"
MCC_CATALOG_SHA256_TRUST_MODE = "mcc_catalog_sha256"
MCC_AUTHENTICATED_ARTIFACT_TRANSPORT = "mcc_authenticated_api"
MAX_ARTIFACT_BYTES = 512 * 1024 * 1024
PORTAL_USER_AGENT = f"mcd-agent/{__version__} portal-commercial/{CONTRACT_VERSION}"
MAX_SAFE_INVENTORY_REVISION = 9007199254740991
INVENTORY_REVISION_ERRORS = frozenset({"inventory_snapshot_revision_conflict", "inventory_snapshot_revision_stale"})


def _safe_inventory_revision_head(value: Any) -> bool:
    return type(value) is int and 0 <= value < MAX_SAFE_INVENTORY_REVISION


class CommercialPortalError(RuntimeError):
    """Safe, typed diagnostics for outbound Portal failures.

    The exception deliberately carries only normalized stage/code/status data;
    response bodies, URLs, query strings, credentials and activation material
    are never retained or rendered.
    """

    def __init__(self, *, stage: str, code: str, http_status: int | None = None, retryable: bool = False, latest_snapshot_revision: int | None = None):
        self.stage = str(stage)
        self.code = str(code)
        self.http_status = int(http_status) if http_status is not None else None
        self.retryable = bool(retryable)
        self.latest_snapshot_revision = latest_snapshot_revision if self.http_status == 409 and self.code in INVENTORY_REVISION_ERRORS and _safe_inventory_revision_head(latest_snapshot_revision) else None
        detail = f" stage={self.stage}"
        if self.http_status is not None:
            detail += f" http_status={self.http_status}"
        detail += f" retryable={str(self.retryable).lower()}"
        super().__init__(f"{self.code}{detail}")

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "stage": self.stage,
            "code": self.code,
            "retryable": self.retryable,
        }
        if self.http_status is not None:
            payload["http_status"] = self.http_status
        if self.latest_snapshot_revision is not None:
            payload["latest_snapshot_revision"] = self.latest_snapshot_revision
        return payload


def _portal_http_error(*, stage: str, status: int, code: str | None = None) -> CommercialPortalError:
    normalized_stage = re.sub(r"[^a-z0-9]+", "_", str(stage).lower()).strip("_") or "request"
    normalized_status = int(status)
    normalized_code = re.sub(r"[^a-z0-9_]+", "_", str(code or "").lower()).strip("_")
    if not normalized_code or len(normalized_code) > 120:
        normalized_code = f"commercial_{normalized_stage}_http_{normalized_status}"
    return CommercialPortalError(
        stage=stage,
        code=normalized_code,
        http_status=normalized_status,
        retryable=normalized_status in {408, 425, 429} or normalized_status >= 500,
    )


def _portal_http_error_from_exception(*, stage: str, exc: HTTPError) -> CommercialPortalError:
    """Keep a bounded, typed Portal error code without retaining response data."""
    code = ""
    head = None
    try:
        raw = exc.read(64 * 1024)
        payload = json.loads(raw.decode("utf-8")) if raw else {}
        candidate = payload.get("code") if isinstance(payload, Mapping) else None
        if isinstance(candidate, str) and re.fullmatch(r"[a-z0-9_]{1,120}", candidate):
            code = candidate
        if isinstance(payload, Mapping) and payload.get("schema") == "portal-error-v1" and payload.get("contract_version") == "1.0" and exc.code == 409 and code in INVENTORY_REVISION_ERRORS:
            candidate_head = payload.get("latest_snapshot_revision")
            if _safe_inventory_revision_head(candidate_head):
                head = candidate_head
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        pass
    error = _portal_http_error(stage=stage, status=exc.code, code=code or None)
    error.latest_snapshot_revision = head
    return error


def _portal_transport_error(*, stage: str) -> CommercialPortalError:
    return CommercialPortalError(stage=stage, code="commercial_portal_transport_error", retryable=True)


def _create_ipv4_connection(address: tuple[str, int], timeout: float | object = socket._GLOBAL_DEFAULT_TIMEOUT, source_address: tuple[str, int] | None = None) -> socket.socket:
    """Create a TCP connection using only A records while retaining the host name."""
    host, port = address
    last_error: OSError | None = None
    infos = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
    for family, socktype, proto, _canonname, sockaddr in infos:
        sock: socket.socket | None = None
        try:
            sock = socket.socket(family, socktype, proto)
            if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                sock.settimeout(timeout)
            if source_address is not None:
                sock.bind(source_address)
            sock.connect(sockaddr)
            return sock
        except OSError as exc:
            last_error = exc
            if sock is not None:
                sock.close()
    if last_error is not None:
        raise last_error
    raise OSError(f"no IPv4 address for {host}")


class _IPv4HTTPSConnection(http.client.HTTPSConnection):
    """HTTPS connection with IPv4 TCP and hostname-based TLS/SNI."""

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._create_connection = _create_ipv4_connection


class _IPv4HTTPSHandler(request.HTTPSHandler):
    def https_open(self, req: request.Request):
        return self.do_open(_IPv4HTTPSConnection, req, context=self._context)


def _portal_urlopen(req: request.Request, *, timeout: int, context: ssl.SSLContext):
    """Open Portal HTTPS over IPv4 without changing the URL host/SNI."""
    opener = request.build_opener(_IPv4HTTPSHandler(context=context))
    return opener.open(req, timeout=timeout)


def _b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _unb64(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def canonical_json(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _sha256(value: bytes) -> str:
    return "sha256:" + hashlib.sha256(value).hexdigest()


def canonical_standalone_settings(values: Mapping[str, Any]) -> dict[str, Any]:
    """Return the one canonical, secret-free settings value set used by MCD."""
    if not isinstance(values, Mapping):
        raise ValueError("commercial_standalone_settings_invalid")
    def wire_value(value: Any) -> Any:
        # JSON has one number type; integral floats use the same wire value
        # as Portal JSON.stringify. Never mutate the source configuration.
        if isinstance(value, float):
            import math
            if not math.isfinite(value):
                raise ValueError("commercial_standalone_settings_invalid_number")
            if value.is_integer() and abs(value) < 1e21:
                return int(value)
        if isinstance(value, Mapping):
            return {key: wire_value(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [wire_value(item) for item in value]
        return value

    return {key: wire_value(value) for key, value in values.items()}


def standalone_settings_etag(values: Mapping[str, Any]) -> str:
    """Hash exactly the settings values represented in Portal inventory."""
    return _sha256(canonical_json(canonical_standalone_settings(values)))


def build_standalone_settings_snapshot(
    values: Mapping[str, Any],
    *,
    revision: int,
    sync: Mapping[str, Any],
) -> dict[str, Any]:
    """Build the durable settings shape shared by inventory and noop checks."""
    clean = canonical_standalone_settings(values)
    return {
        "values": clean,
        "revision": int(revision),
        "etag": standalone_settings_etag(clean),
        "sync": dict(sync),
    }


def canonical_inventory_content(inventory: Mapping[str, Any]) -> dict[str, Any]:
    """Return durable inventory content with only transport volatility removed."""
    if not isinstance(inventory, Mapping):
        raise ValueError("commercial_inventory_invalid")
    content = dict(inventory)
    for key in INVENTORY_VOLATILE_FIELDS:
        content.pop(key, None)
    return content


def inventory_durable_hash(inventory: Mapping[str, Any]) -> str:
    """Hash the complete durable inventory, excluding only volatile transport fields."""
    return _sha256(canonical_json(canonical_inventory_content(inventory)))


def inventory_semantic_content(inventory: Mapping[str, Any]) -> dict[str, Any]:
    """Return inventory facts without transport fields or the monotonic counter."""
    content = canonical_inventory_content(inventory)
    content.pop("snapshot_revision", None)
    return content


def inventory_semantic_hash(inventory: Mapping[str, Any]) -> str:
    """Hash inventory facts independently of transport identity and revision."""
    return _sha256(canonical_json(inventory_semantic_content(inventory)))


PORTAL_INVENTORY_LOCAL_PROVENANCE_FIELDS = frozenset(
    {"identity_source", "local_identity", "source_instance_id"}
)
PORTAL_INVENTORY_LOCAL_TOP_LEVEL_FIELDS = frozenset({"installation"})


def portal_inventory_semantic_content(inventory: Mapping[str, Any]) -> dict[str, Any]:
    """Project inventory to the published Portal snapshot shape before hashing."""
    content = inventory_semantic_content(inventory)
    # ``installation`` is an agent-local registration descriptor. The
    # published Portal snapshot stores its canonical binding separately and
    # does not retain this compatibility projection.
    for field in PORTAL_INVENTORY_LOCAL_TOP_LEVEL_FIELDS:
        content.pop(field, None)
    instances = content.get("instances")
    if isinstance(instances, list):
        normalized = []
        for item in instances:
            if not isinstance(item, Mapping):
                raise ValueError("commercial_inventory_instances_invalid")
            normalized.append(
                {
                    key: value
                    for key, value in item.items()
                    if key not in PORTAL_INVENTORY_LOCAL_PROVENANCE_FIELDS
                }
            )
        content["instances"] = normalized
    return content


def portal_inventory_semantic_hash(inventory: Mapping[str, Any]) -> str:
    """Hash the exact normalized inventory shape accepted and stored by Portal."""
    return _sha256(canonical_json(portal_inventory_semantic_content(inventory)))


def _valid_inventory_hash(value: object) -> bool:
    text = str(value or "")
    return len(text) == 71 and text.startswith("sha256:") and all(char in "0123456789abcdef" for char in text[7:])


def _host_fingerprint() -> str:
    return "sha256:" + hashlib.sha256(socket.gethostname().encode()).hexdigest()


def portal_state_identity(state: Any, installation_id: str | None = None) -> dict[str, str]:
    if state.get("identity_kind") == "dns":
        if installation_id is not None and state.get("ownership") == "sales_snap_managed":
            installations = state.get("installation_ids")
            matches = [uid for uid, value in installations.items() if str(value) == str(installation_id)] if isinstance(installations, Mapping) else []
            if len(matches) != 1:
                raise ValueError("commercial_managed_installation_identity_ambiguous")
            records = state.get("managed_instances")
            record = records.get(matches[0]) if isinstance(records, Mapping) else None
            if not isinstance(record, Mapping) or record.get("instance_uid") != matches[0] or record.get("installation_id") != str(installation_id):
                raise ValueError("commercial_managed_installation_identity_invalid")
            return identity_coordinate({"identity_kind": "dns", "local_identity": record.get("dns_name")})
        return identity_coordinate({"identity_kind": "dns", "local_identity": state.get("local_identity")})
    return {"host_fingerprint": str(state.get("host_fingerprint") or _host_fingerprint())}


def _require_https(url: str) -> None:
    if not str(url).lower().startswith("https://"):
        raise ValueError("commercial_portal_https_required")


def build_portal_mcd_poll_request(*, request_id: str, idempotency_key: str, binding: Mapping[str, str], cursor: str | None, wait_ms: int, backoff_ms: int) -> dict[str, Any]:
    """Build the exact Stage2 outbound poll envelope."""
    if not request_id or not idempotency_key:
        raise ValueError("portal_mcd_poll_request_invalid")
    required = tuple(channel_binding(binding))
    if any(not str(binding.get(key) or "") for key in required):
        raise ValueError("portal_mcd_poll_request_binding_invalid")
    wait = int(wait_ms)
    backoff = int(backoff_ms)
    if wait < 0 or wait > PORTAL_MCD_MAX_LONG_POLL_MS or backoff < 0 or backoff > PORTAL_MCD_MAX_BACKOFF_MS:
        raise ValueError("portal_mcd_poll_request_invalid")
    return {
        "schema": PORTAL_MCD_POLL_REQUEST_SCHEMA,
        "contract_version": PORTAL_MCD_ADOPT_CONTRACT_VERSION,
        "request_id": str(request_id),
        "idempotency_key": str(idempotency_key),
        "binding": {key: str(binding[key]) for key in required},
        "direction": "mcd_to_portal",
        "cursor": None if cursor is None or cursor == "" else str(cursor),
        "wait_ms": wait,
        "backoff_ms": backoff,
    }


def verify_portal_mcd_poll_response(response: Mapping[str, Any], *, public_keys: Mapping[str, str] | None = None, expected_request_id: str, expected_idempotency_key: str, expected_binding: Mapping[str, str]) -> dict[str, Any]:
    """Validate an unsigned API-key-authenticated Portal poll response."""
    if response.get("schema") != PORTAL_MCD_POLL_RESPONSE_SCHEMA or response.get("contract_version") != PORTAL_MCD_ADOPT_CONTRACT_VERSION:
        raise ValueError("portal_mcd_poll_response_invalid")
    if response.get("request_id") != expected_request_id or response.get("idempotency_key") != expected_idempotency_key:
        raise ValueError("portal_mcd_poll_response_idempotency_mismatch")
    binding = response.get("binding")
    if not isinstance(binding, Mapping) or channel_binding(binding) != channel_binding(expected_binding):
        raise ValueError("portal_mcd_poll_response_binding_mismatch")
    next_cursor = response.get("next_command_cursor", response.get("next_cursor"))
    commands = response.get("commands")
    retry_after_ms = response.get("retry_after_ms")
    if not ((isinstance(next_cursor, str) and next_cursor) or (isinstance(next_cursor, int) and not isinstance(next_cursor, bool) and next_cursor >= 0)) or not isinstance(commands, list) or any(not isinstance(command, Mapping) for command in commands) or isinstance(retry_after_ms, bool) or not isinstance(retry_after_ms, int) or retry_after_ms < 0 or retry_after_ms > PORTAL_MCD_MAX_BACKOFF_MS:
        raise ValueError("portal_mcd_poll_response_invalid")
    _assert_no_contract_secrets(response)
    return {"next_cursor": str(next_cursor), "commands": [dict(command) for command in commands], "retry_after_ms": retry_after_ms}


def verify_portal_mcd_attach_response(response: Mapping[str, Any], *, public_keys: Mapping[str, str] | None = None, expected_request_id: str, expected_idempotency_key: str, expected_binding: Mapping[str, str]) -> dict[str, Any]:
    """Validate the API-key-authenticated installation binding returned by adoption."""
    if response.get("schema") != "portal-mcd-attach-v1" or response.get("contract_version") != PORTAL_MCD_ADOPT_CONTRACT_VERSION:
        raise ValueError("portal_mcd_attach_response_invalid")
    if response.get("request_id") != expected_request_id or response.get("idempotency_key") != expected_idempotency_key:
        raise ValueError("portal_mcd_attach_response_idempotency_mismatch")
    binding = response.get("binding")
    if not isinstance(binding, Mapping) or channel_binding(binding) != channel_binding(expected_binding):
        raise ValueError("portal_mcd_attach_response_binding_mismatch")
    connection = response.get("connection")
    inventory = response.get("inventory")
    if response.get("status") not in {"attached", "already_attached"} or not isinstance(connection, Mapping) or connection.get("status") != "active" or connection.get("channel_contract") != PORTAL_MCD_ADOPT_CONTRACT_VERSION or not isinstance(inventory, Mapping) or inventory.get("schema") != "portal-mcd-inventory-snapshot-v1" or inventory.get("complete") is not True:
        raise ValueError("portal_mcd_attach_response_invalid")
    _assert_no_contract_secrets(response)
    return dict(response)


def verify_signed_job(job: Mapping[str, Any], public_keys: Mapping[str, str] | None = None, *, now: float | None = None) -> dict[str, Any]:
    """Validate a Portal job envelope without a second signing-key layer."""
    import time

    if job.get("schema") != "portal-mcd-job-delivery-v1" or job.get("contract_version") != CONTRACT_VERSION:
        raise ValueError("commercial_job_schema_unsupported")
    item = job.get("job")
    if not isinstance(item, dict):
        raise ValueError("commercial_job_missing")
    required = ("job_id", "idempotency_key", "agent_id", "installation_id", "command", "issued_at", "expires_at", "nonce", "scope", "package")
    if any(not item.get(key) for key in required):
        raise ValueError("commercial_job_fields_missing")
    current = time.time() if now is None else float(now)
    if not isinstance(item["issued_at"], str) or not isinstance(item["expires_at"], str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z", item["issued_at"]) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z", item["expires_at"]):
        raise ValueError("commercial_job_time_invalid")
    try:
        issued = datetime.fromisoformat(str(item["issued_at"]).replace("Z", "+00:00")).timestamp()
        expires = datetime.fromisoformat(str(item["expires_at"]).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("commercial_job_time_invalid") from exc
    if expires <= issued or current < issued - 60 or current >= expires:
        raise ValueError("commercial_job_expired_or_not_yet_valid")
    scope = item["scope"]
    package = item["package"]
    if not isinstance(scope, dict) or not isinstance(package, dict):
        raise ValueError("commercial_job_shape_invalid")
    if item["scope"].get("agent_id") != item["agent_id"] or item["scope"].get("installation_id") != item["installation_id"]:
        raise ValueError("commercial_job_scope_mismatch")
    allowed_commands = item["scope"].get("allowed_commands")
    if isinstance(allowed_commands, list) and item["command"] not in allowed_commands:
        raise ValueError("commercial_job_command_not_allowed")
    digest = str(package.get("sha256") or package.get("digest") or "").lower()
    if digest.startswith("sha256:"):
        digest = digest[7:]
    if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
        raise ValueError("commercial_package_digest_invalid")
    scoped_digest = str(item["scope"].get("artifact_sha256") or "").lower().removeprefix("sha256:")
    if scoped_digest and scoped_digest != digest:
        raise ValueError("commercial_job_artifact_scope_mismatch")
    if not package.get("package_id") or not package.get("revision") or not package.get("media_type"):
        raise ValueError("commercial_package_identity_missing")
    size = int(package.get("size_bytes") or 0)
    if size < 0 or size > MAX_ARTIFACT_BYTES:
        raise ValueError("commercial_package_size_invalid")
    applicability = package.get("applicability")
    if not isinstance(applicability, dict):
        raise ValueError("commercial_package_applicability_missing")
    return {"job_id": str(item["job_id"]), "idempotency_key": str(item["idempotency_key"]), "command": str(item["command"]), "package_id": str(package["package_id"]), "revision": str(package["revision"]), "digest": "sha256:" + digest, "size_bytes": size, "media_type": str(package["media_type"]), "applicability": applicability}


def _require_sha256_digest(value: object, code: str) -> str:
    digest = str(value or "").lower()
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise ValueError(code)
    return digest


def _require_contract_string(value: object, code: str, *, maximum: int = 512) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ValueError(code)
    return value.strip()


def _artifact_trust_key(value: object, code: str) -> dict[str, Any]:
    if not isinstance(value, Mapping) or set(value) - {"algorithm", "key_id", "value", "status", "not_before", "not_after"}:
        raise ValueError(code)
    if value.get("algorithm") != "ed25519" or value.get("status") not in {"active", "revoked"}:
        raise ValueError(code)
    key_id = _require_contract_string(value.get("key_id"), code, maximum=128)
    if not re.fullmatch(r"[A-Za-z0-9._-]+", key_id):
        raise ValueError(code)
    public = _require_contract_string(value.get("value"), code, maximum=43)
    if len(public) != 43 or not re.fullmatch(r"[A-Za-z0-9_-]{43}", public):
        raise ValueError(code)
    result: dict[str, Any] = {"algorithm": "ed25519", "key_id": key_id, "value": public, "status": value["status"]}
    for field in ("not_before", "not_after"):
        if field in value:
            item = value[field]
            if item is not None:
                item = _require_contract_string(item, code, maximum=64)
                try:
                    datetime.fromisoformat(item.replace("Z", "+00:00"))
                except (TypeError, ValueError, OverflowError) as exc:
                    raise ValueError(code) from exc
            result[field] = item
    if result.get("not_before") and result.get("not_after"):
        before = datetime.fromisoformat(str(result["not_before"]).replace("Z", "+00:00"))
        after = datetime.fromisoformat(str(result["not_after"]).replace("Z", "+00:00"))
        if after <= before:
            raise ValueError(code)
    return result


def _normalize_artifact_trust_keys(value: object, code: str) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise ValueError(code)
    keys = [_artifact_trust_key(item, code) for item in value]
    keys.sort(key=lambda item: item["key_id"])
    if len({item["key_id"] for item in keys}) != len(keys):
        raise ValueError(code)
    return keys


def _artifact_trust_digest(keys: list[dict[str, Any]]) -> str:
    return _sha256(canonical_json({
        "schema": PORTAL_ARTIFACT_TRUST_SCHEMA,
        "contract_version": PORTAL_ARTIFACT_TRUST_CONTRACT_VERSION,
        "trust_domain": PORTAL_ARTIFACT_TRUST_DOMAIN,
        "keys": keys,
    }))


def validate_portal_artifact_trust(value: object, *, code: str = "portal_artifact_trust_invalid") -> dict[str, Any]:
    if not isinstance(value, Mapping) or set(value) != {"schema", "contract_version", "trust_domain", "trust_revision", "trust_digest", "keys"}:
        raise ValueError(code)
    if value.get("schema") != PORTAL_ARTIFACT_TRUST_SCHEMA or value.get("contract_version") != PORTAL_ARTIFACT_TRUST_CONTRACT_VERSION or value.get("trust_domain") != PORTAL_ARTIFACT_TRUST_DOMAIN:
        raise ValueError(code)
    revision = value.get("trust_revision")
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
        raise ValueError(code)
    keys = _normalize_artifact_trust_keys(value.get("keys"), code)
    digest = _require_sha256_digest(value.get("trust_digest"), code)
    if digest != _artifact_trust_digest(keys):
        raise ValueError(f"{code}_revision")
    return {"schema": PORTAL_ARTIFACT_TRUST_SCHEMA, "contract_version": PORTAL_ARTIFACT_TRUST_CONTRACT_VERSION, "trust_domain": PORTAL_ARTIFACT_TRUST_DOMAIN, "trust_revision": revision, "trust_digest": digest, "keys": keys}


def validate_portal_artifact_trust_update(value: object, *, code: str = "portal_artifact_trust_update_invalid") -> dict[str, Any]:
    required = {"schema", "contract_version", "command_id", "delivery_cursor", "request_id", "idempotency_key", "binding", "trust_domain", "trust_revision", "trust_digest", "keys", "issued_at", "expires_at"}
    if not isinstance(value, Mapping) or set(value) != required:
        raise ValueError(code)
    if value.get("schema") != PORTAL_ARTIFACT_TRUST_UPDATE_SCHEMA or value.get("contract_version") != PORTAL_ARTIFACT_TRUST_CONTRACT_VERSION or value.get("trust_domain") != PORTAL_ARTIFACT_TRUST_DOMAIN:
        raise ValueError(code)
    command_id = _require_contract_string(value.get("command_id"), code, maximum=128)
    request_id = _require_contract_string(value.get("request_id"), code)
    idempotency_key = _require_contract_string(value.get("idempotency_key"), code, maximum=128)
    cursor = value.get("delivery_cursor")
    if isinstance(cursor, bool) or not isinstance(cursor, int) or cursor < 1:
        raise ValueError(code)
    binding = value.get("binding")
    if not isinstance(binding, Mapping):
        raise ValueError(code)
    normalized_binding = channel_binding(binding)
    if set(binding) != set(normalized_binding):
        raise ValueError(code)
    if "host_fingerprint" in normalized_binding:
        _require_sha256_digest(normalized_binding["host_fingerprint"], code)
    revision = value.get("trust_revision")
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
        raise ValueError(code)
    keys = _normalize_artifact_trust_keys(value.get("keys"), code)
    digest = _require_sha256_digest(value.get("trust_digest"), code)
    if digest != _artifact_trust_digest(keys):
        raise ValueError(f"{code}_revision")
    issued_at = _require_contract_string(value.get("issued_at"), code, maximum=64)
    expires_at = _require_contract_string(value.get("expires_at"), code, maximum=64)
    try:
        issued = datetime.fromisoformat(issued_at.replace("Z", "+00:00"))
        expires = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(code) from exc
    if expires <= issued:
        raise ValueError(f"{code}_time")
    return {"schema": PORTAL_ARTIFACT_TRUST_UPDATE_SCHEMA, "contract_version": PORTAL_ARTIFACT_TRUST_CONTRACT_VERSION, "command_id": command_id, "delivery_cursor": cursor, "request_id": request_id, "idempotency_key": idempotency_key, "binding": normalized_binding, "trust_domain": PORTAL_ARTIFACT_TRUST_DOMAIN, "trust_revision": revision, "trust_digest": digest, "keys": keys, "issued_at": issued_at, "expires_at": expires_at}


def portal_artifact_trust_keys(value: object) -> dict[str, dict[str, Any] | str]:
    """Return verifier material while preserving canonical key status metadata."""
    if isinstance(value, Mapping) and value.get("schema") == PORTAL_ARTIFACT_TRUST_SCHEMA:
        trust = validate_portal_artifact_trust(value)
        return {key["key_id"]: dict(key) for key in trust["keys"]}
    if isinstance(value, Mapping):
        return {str(key): item for key, item in value.items() if isinstance(item, (str, Mapping))}
    return {}


def _assert_no_contract_secrets(value: object) -> None:
    if isinstance(value, Mapping):
        for key, child in value.items():
            if re.search(r"password|private.?key|secret|activation.?code|agent.?credential|enrollment.?token|access.?token", str(key), re.I):
                raise ValueError("self_hosted_mcd_secret_in_contract")
            _assert_no_contract_secrets(child)
    elif isinstance(value, list):
        for child in value:
            _assert_no_contract_secrets(child)


def _public_commercial_key_metadata(value: Mapping[str, Any]) -> dict[str, Any]:
    """Persist only non-secret commercial-key identity metadata."""
    def clean(item: object) -> object:
        if isinstance(item, Mapping):
            return {
                str(key): clean(child)
                for key, child in item.items()
                if not re.search(r"password|private.?key|secret|activation.?code|agent.?credential|enrollment.?token|access.?token", str(key), re.I)
            }
        if isinstance(item, list):
            return [clean(child) for child in item]
        return item
    result = clean(value)
    return result if isinstance(result, dict) else {}


def _self_hosted_facts_digest(facts: Mapping[str, Any]) -> str:
    normalized = dict(facts)
    normalized["capabilities"] = sorted(set(str(item) for item in normalized.get("capabilities", [])))
    return _sha256(canonical_json(normalized))


def _validate_self_hosted_facts(value: object) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError("self_hosted_mcd_facts_invalid")
    required = ("os_id", "os_version", "architecture", "package_manager", "capabilities", "target_kind")
    if any(not isinstance(value.get(key), str) or not str(value.get(key)).strip() for key in required[:4]):
        raise ValueError("self_hosted_mcd_facts_invalid")
    if value.get("target_kind") not in {"new_server", "existing_server"}:
        raise ValueError("self_hosted_mcd_facts_invalid")
    capabilities = value.get("capabilities")
    if not isinstance(capabilities, list) or any(not isinstance(item, str) or not item.strip() for item in capabilities):
        raise ValueError("self_hosted_mcd_facts_invalid")
    normalized = {
        "os_id": str(value["os_id"]).strip(),
        "os_version": str(value["os_version"]).strip(),
        "architecture": str(value["architecture"]).strip(),
        "package_manager": str(value["package_manager"]).strip(),
        "capabilities": sorted(set(str(item).strip() for item in capabilities)),
        "target_kind": str(value["target_kind"]),
    }
    optional = {"detector_schema", "classification_reason", "classification_evidence"}
    if set(value) - set(normalized) - optional:
        raise ValueError("self_hosted_mcd_facts_invalid")
    if "detector_schema" in value:
        if not isinstance(value["detector_schema"], str) or not str(value["detector_schema"]).strip():
            raise ValueError("self_hosted_mcd_facts_invalid")
    if ("classification_reason" in value) != ("classification_evidence" in value):
        raise ValueError("self_hosted_mcd_facts_invalid")
    if "classification_reason" in value:
        reason = value["classification_reason"]
        evidence = value["classification_evidence"]
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 256 or not isinstance(evidence, Mapping):
            raise ValueError("self_hosted_mcd_facts_invalid")
        normalized["classification_reason"] = reason.strip()
        normalized["classification_evidence"] = dict(evidence)
    return normalized


def _validate_self_hosted_scenario(value: object) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError("self_hosted_mcd_scenario_binding_invalid")
    mode = value.get("mode")
    if mode not in {"bootstrap", "scan"}:
        raise ValueError("self_hosted_mcd_scenario_binding_invalid")
    return {
        "scenario_id": _require_contract_string(value.get("scenario_id"), "self_hosted_mcd_scenario_binding_invalid"),
        "revision": _require_contract_string(value.get("revision"), "self_hosted_mcd_scenario_binding_invalid"),
        "mode": mode,
        "artifact_digest": _require_sha256_digest(value.get("artifact_digest"), "self_hosted_mcd_scenario_binding_invalid"),
    }


def _validate_self_hosted_artifact_pin(value: object, code: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(code)
    size = value.get("artifact_size_bytes")
    if isinstance(size, bool) or not isinstance(size, int) or size <= 0 or size > MAX_ARTIFACT_BYTES:
        raise ValueError(f"{code}_size")
    digest = _require_sha256_digest(value.get("artifact_digest"), f"{code}_digest")
    media_type = _require_contract_string(value.get("artifact_media_type"), f"{code}_media_type")
    revision = _require_contract_string(value.get("artifact_revision"), f"{code}_revision")
    # Artifact transport is authenticated separately by the Portal API key;
    # the artifact contract carries only immutable size/SHA-256 integrity.
    # Accept the former mode label as a legacy wire value, but never require
    # or inspect its old signature metadata.
    trust_mode = str(value.get("artifact_trust_mode") or "https_sha256").strip()
    if trust_mode == MCC_CATALOG_SHA256_TRUST_MODE:
        if media_type not in {"application/x-sh", "application/x-elf"}:
            raise ValueError(f"{code}_media_type")
        if value.get("artifact_transport") != MCC_AUTHENTICATED_ARTIFACT_TRANSPORT:
            raise ValueError(f"{code}_transport")
        path = value.get("artifact_path")
        if (
            not isinstance(path, str)
            or not path.startswith("/")
            or "://" in path
            or "\x00" in path
            or any(part in {"", ".", ".."} for part in path.split("/")[1:])
        ):
            raise ValueError(f"{code}_path")
        grant = value.get("artifact_grant")
        if not isinstance(grant, str) or not grant.strip() or len(grant) > 512:
            raise ValueError(f"{code}_grant")
        catalog = value.get("trusted_catalog")
        if not isinstance(catalog, Mapping) or set(catalog) != {"source", "transport", "status", "revision", "artifact_digest"}:
            raise ValueError(f"{code}_catalog")
        if catalog.get("source") != "mcc" or catalog.get("transport") != MCC_AUTHENTICATED_ARTIFACT_TRANSPORT or catalog.get("status") != "active":
            raise ValueError(f"{code}_catalog")
        catalog_revision = _require_contract_string(catalog.get("revision"), f"{code}_catalog")
        catalog_digest = _require_sha256_digest(catalog.get("artifact_digest"), f"{code}_catalog")
        if catalog_revision != revision or catalog_digest != digest:
            raise ValueError(f"{code}_catalog_binding_mismatch")
        if "signature" in value:
            raise ValueError(f"{code}_signature_forbidden")
        return {
            "artifact_trust_mode": MCC_CATALOG_SHA256_TRUST_MODE,
            "artifact_transport": MCC_AUTHENTICATED_ARTIFACT_TRANSPORT,
            "artifact_path": path,
            "artifact_grant": grant,
            "trusted_catalog": dict(catalog),
            "artifact_digest": digest,
            "artifact_size_bytes": size,
            "artifact_media_type": media_type,
            "artifact_revision": revision,
        }
    if trust_mode not in {"https_sha256", "sha256_https", "ed25519"}:
        raise ValueError(f"{code}_trust_mode")
    uri = value.get("artifact_uri")
    if not isinstance(uri, str) or not uri.startswith("https://"):
        raise ValueError(f"{code}_uri")
    return {
        "artifact_trust_mode": "https_sha256",
        "artifact_uri": uri,
        "artifact_digest": digest,
        "artifact_size_bytes": size,
        "artifact_media_type": media_type,
        "artifact_revision": revision,
    }


def verify_self_hosted_mcd_job(
    job: Mapping[str, Any],
    portal_keys: Mapping[str, str],
    *,
    expected_agent_id: str | None = None,
    expected_installation_id: str | None = None,
    expected_commercial_key_id: str | None = None,
    expected_host_fingerprint: str | None = None,
    expected_local_identity: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Validate the exact Portal self-hosted MCD v2 envelope."""
    if not isinstance(job, Mapping):
        raise ValueError("self_hosted_mcd_job_invalid")
    _assert_no_contract_secrets(job)
    contract_version = job.get("contract_version")
    if job.get("schema") != SELF_HOSTED_MCD_JOB_SCHEMA or contract_version not in SELF_HOSTED_MCD_CONTRACT_VERSIONS:
        raise ValueError("self_hosted_mcd_job_invalid")
    required = ("job_id", "request_id", "idempotency_key", "account_id", "commercial_key_id", "agent_id", "installation_id", "scenario", "applicability", "scenario_artifact", "execution", "issued_at", "expires_at", "nonce")
    if any(not job.get(key) for key in required):
        raise ValueError("self_hosted_mcd_job_fields_missing")
    identity = {key: _require_contract_string(job.get(key), "self_hosted_mcd_job_invalid") for key in ("job_id", "request_id", "idempotency_key", "account_id", "commercial_key_id", "agent_id", "installation_id", "nonce")}
    coordinate = identity_coordinate(job)
    host_fingerprint = coordinate.get("host_fingerprint", "")
    if host_fingerprint:
        _require_sha256_digest(host_fingerprint, "self_hosted_mcd_host_fingerprint_invalid")
    if expected_local_identity and coordinate != {"identity_kind": "dns", "local_identity": expected_local_identity}:
        raise ValueError("self_hosted_mcd_binding_mismatch")
    if coordinate.get("identity_kind") == "dns" and contract_version != SELF_HOSTED_MCD_CONTRACT_VERSION:
        raise ValueError("self_hosted_mcd_dns_contract_invalid")
    for key, expected in (("agent_id", expected_agent_id), ("installation_id", expected_installation_id), ("commercial_key_id", expected_commercial_key_id), ("host_fingerprint", expected_host_fingerprint)):
        if expected and identity.get(key, host_fingerprint if key == "host_fingerprint" else None) != expected:
            raise ValueError("self_hosted_mcd_binding_mismatch")
    scenario = _validate_self_hosted_scenario(job.get("scenario"))
    applicability = job.get("applicability")
    if not isinstance(applicability, Mapping):
        raise ValueError("self_hosted_mcd_applicability_invalid")
    facts = _validate_self_hosted_facts(applicability.get("facts"))
    if _require_sha256_digest(applicability.get("facts_digest"), "self_hosted_mcd_facts_digest_invalid") != _self_hosted_facts_digest(facts):
        raise ValueError("self_hosted_mcd_facts_digest_invalid")
    bootstrap = None
    if contract_version == SELF_HOSTED_MCD_LEGACY_CONTRACT_VERSION:
        bootstrap = _validate_self_hosted_artifact_pin(job.get("bootstrap_artifact"), "self_hosted_mcd_bootstrap_artifact_invalid")
    elif "bootstrap_artifact" in job:
        raise ValueError("self_hosted_mcd_bootstrap_artifact_forbidden")
    scenario_artifact = _validate_self_hosted_artifact_pin(job.get("scenario_artifact"), "self_hosted_mcd_scenario_artifact_invalid")
    if scenario_artifact["artifact_digest"] != scenario["artifact_digest"]:
        raise ValueError("self_hosted_mcd_scenario_digest_mismatch")
    if scenario_artifact["artifact_revision"] != scenario["revision"]:
        raise ValueError("self_hosted_mcd_scenario_revision_mismatch")
    execution = job.get("execution")
    if not isinstance(execution, Mapping) or execution.get("primitive") != "scenario.apply" or execution.get("version") != "1.0":
        raise ValueError("self_hosted_mcd_execution_invalid")
    stage_selection = job.get("stage_selection")
    if contract_version == SELF_HOSTED_MCD_CONTRACT_VERSION:
        if stage_selection is None:
            if "stage" in execution:
                raise ValueError("self_hosted_mcd_execution_stage_mismatch")
        elif not isinstance(stage_selection, Mapping):
            raise ValueError("self_hosted_mcd_stage_selection_invalid")
    if contract_version == SELF_HOSTED_MCD_CONTRACT_VERSION and isinstance(stage_selection, Mapping):
        if set(stage_selection) != {"stage_id", "sequence", "operation", "depends_on"}:
            raise ValueError("self_hosted_mcd_stage_selection_invalid")
        stage_id = stage_selection.get("stage_id")
        sequence = stage_selection.get("sequence")
        operation = stage_selection.get("operation")
        depends_on = stage_selection.get("depends_on")
        if not isinstance(stage_id, str) or not stage_id.strip() or isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 1 or not isinstance(operation, str) or not operation.strip() or not isinstance(depends_on, list):
            raise ValueError("self_hosted_mcd_stage_selection_invalid")
        if any(not isinstance(item, str) or not item.strip() or item == stage_id for item in depends_on) or len(set(depends_on)) != len(depends_on):
            raise ValueError("self_hosted_mcd_stage_selection_invalid")
        execution_stage = execution.get("stage")
        if not isinstance(execution_stage, Mapping) or set(execution_stage) != {"stage_id", "sequence", "operation"} or dict(execution_stage) != {key: stage_selection[key] for key in ("stage_id", "sequence", "operation")}:
            raise ValueError("self_hosted_mcd_execution_stage_mismatch")
    elif contract_version != SELF_HOSTED_MCD_CONTRACT_VERSION and stage_selection is not None:
        raise ValueError("self_hosted_mcd_stage_selection_forbidden")
    issued_text = _require_contract_string(job.get("issued_at"), "self_hosted_mcd_job_time_invalid")
    expires_text = _require_contract_string(job.get("expires_at"), "self_hosted_mcd_job_time_invalid")
    try:
        issued = datetime.fromisoformat(issued_text.replace("Z", "+00:00")).timestamp()
        expires = datetime.fromisoformat(expires_text.replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("self_hosted_mcd_job_time_invalid") from exc
    current = time.time() if now is None else float(now)
    if expires <= issued or current < issued - 60 or current >= expires:
        raise ValueError("self_hosted_mcd_job_expired_or_not_yet_valid")
    return {"job": dict(job), "contract_version": str(contract_version), "scenario": scenario, "facts": facts, "bootstrap_artifact": bootstrap, "scenario_artifact": scenario_artifact, "stage_selection": dict(stage_selection) if isinstance(stage_selection, Mapping) else None, "job_id": identity["job_id"], "idempotency_key": identity["idempotency_key"], **coordinate}


def verify_self_hosted_external_artifact(
    pin: Mapping[str, Any],
    artifact: bytes,
    publisher_keys: Mapping[str, Any],
    *,
    kind: str,
    signature_domain: bytes | None = None,
) -> dict[str, Any]:
    """Verify exact bytes using only the immutable SHA-256 artifact pin.

    The trusted MCC catalog path is authenticated by the MCC API transport and
    catalog/job metadata; it deliberately verifies SHA-256 only and does not
    claim that the digest authenticates an artifact author. Legacy signature
    fields are ignored and are not part of the normalized contract.
    """
    normalized = _validate_self_hosted_artifact_pin(pin, f"self_hosted_mcd_{kind}_artifact_invalid")
    if len(artifact) != normalized["artifact_size_bytes"] or hashlib.sha256(artifact).hexdigest() != normalized["artifact_digest"][7:]:
        raise ValueError("self_hosted_mcd_artifact_integrity_invalid")
    return normalized


def download_external_artifact(uri: str, *, expected_size: int, timeout_sec: int = 35) -> bytes:
    """Fetch one pinned HTTPS artifact with a strict bounded response size."""
    if not isinstance(uri, str) or not uri.startswith("https://"):
        raise ValueError("self_hosted_mcd_artifact_uri_invalid")
    expected = int(expected_size)
    if expected <= 0 or expected > MAX_ARTIFACT_BYTES:
        raise ValueError("self_hosted_mcd_artifact_size_invalid")
    req = request.Request(uri, headers={"Accept": "application/octet-stream", "User-Agent": PORTAL_USER_AGENT}, method="GET")
    try:
        with _portal_urlopen(req, timeout=max(1, min(60, int(timeout_sec))), context=ssl.create_default_context()) as response:
            body = response.read(expected + 1)
    except HTTPError as exc:
        raise _portal_http_error(stage="artifact.download", status=exc.code) from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise _portal_transport_error(stage="artifact.download") from exc
    if len(body) != expected:
        raise CommercialPortalError(stage="artifact.download", code="self_hosted_mcd_artifact_size_mismatch")
    return body


class CommercialState:
    """Small durable Portal state store, isolated from corporate MCC state."""

    def __init__(self, path: str, *, read_only: bool = False):
        self.path = str(path)
        self.read_only = bool(read_only)
        if self.read_only:
            if not Path(self.path).is_file() or Path(self.path).is_symlink():
                raise ValueError("commercial_state_read_only_existing_file_required")
            with self._connect() as db:
                db.execute("SELECT key, value FROM commercial_meta LIMIT 0")
            return
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS commercial_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS commercial_nonces (nonce TEXT PRIMARY KEY, seen_at REAL NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS commercial_receipts (job_id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS commercial_usage_sequences (metric TEXT PRIMARY KEY, value INTEGER NOT NULL)")
            # Agent, Portal job-signing, and artifact-signing material is
            # retired. Existing state is scrubbed on open; the commercial
            # lane uses only the API credential over HTTPS and SHA-256 checks.
            db.execute(
                "DELETE FROM commercial_meta WHERE key IN ("
                "'agent_private_key','agent_key_id','portal_job_signing_keys',"
                "'portal_artifact_trust_v1','portal_artifact_signing_keys',"
                "'portal_artifact_trust_revision','portal_artifact_trust_digest',"
                "'portal_artifact_trust_domain','portal_artifact_trust_source',"
                "'portal_artifact_trust_updates_v1','portal_mcc_publisher_keys'"
                ")"
            )
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def _connect(self, **kwargs: Any) -> sqlite3.Connection:
        if self.read_only:
            return connect_state_db(
                Path(self.path).resolve().as_uri() + "?mode=ro",
                uri=True,
                read_only=True,
                **kwargs,
            )
        return connect_state_db(self.path, **kwargs)

    def get(self, key: str) -> Any:
        with self._connect() as db:
            row = db.execute("SELECT value FROM commercial_meta WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def contains(self, key: str) -> bool:
        with self._connect() as db:
            row = db.execute("SELECT 1 FROM commercial_meta WHERE key=?", (str(key),)).fetchone()
        return row is not None

    def put(self, key: str, value: Any) -> None:
        with self._connect() as db:
            db.execute("INSERT INTO commercial_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, json.dumps(value, ensure_ascii=True, sort_keys=True)))

    def put_many(self, values: Mapping[str, Any], *, delete_keys: tuple[str, ...] = ()) -> None:
        """Commit a related state transition as one durable transaction."""
        with self._connect(timeout=30) as db:
            db.execute("BEGIN IMMEDIATE")
            for key in delete_keys:
                db.execute("DELETE FROM commercial_meta WHERE key=?", (str(key),))
            for key, value in values.items():
                db.execute(
                    "INSERT INTO commercial_meta(key,value) VALUES(?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (str(key), json.dumps(value, ensure_ascii=True, sort_keys=True)),
                )

    def compare_and_swap_many(
        self,
        expected: Mapping[str, Any],
        values: Mapping[str, Any],
        *,
        delete_keys: tuple[str, ...] = (),
    ) -> bool:
        """Atomically replace related values only when every decoded value matches."""
        with self._connect(timeout=30) as db:
            db.execute("BEGIN IMMEDIATE")
            for key, expected_value in expected.items():
                row = db.execute("SELECT value FROM commercial_meta WHERE key=?", (str(key),)).fetchone()
                current = json.loads(row[0]) if row else None
                if current != expected_value:
                    return False
            for key in delete_keys:
                db.execute("DELETE FROM commercial_meta WHERE key=?", (str(key),))
            for key, value in values.items():
                db.execute(
                    "INSERT INTO commercial_meta(key,value) VALUES(?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (str(key), json.dumps(value, ensure_ascii=True, sort_keys=True)),
                )
        return True

    def compare_and_swap(self, key: str, expected: Any, value: Any) -> bool:
        """Atomically replace one state value only when its decoded value matches."""
        return self.compare_and_swap_many({key: expected}, {key: value})

    def continuity_digest(self, *, exclude_meta_keys: tuple[str, ...] = ()) -> str:
        """Hash all durable commercial state except explicitly mutable metadata."""
        excluded = {str(key) for key in exclude_meta_keys}
        with self._connect(timeout=30) as db:
            meta = [
                [str(key), str(value)]
                for key, value in db.execute("SELECT key,value FROM commercial_meta ORDER BY key")
                if str(key) not in excluded
            ]
            nonces = [list(row) for row in db.execute("SELECT nonce,seen_at FROM commercial_nonces ORDER BY nonce")]
            receipts = [list(row) for row in db.execute("SELECT job_id,payload FROM commercial_receipts ORDER BY job_id")]
            usage = [list(row) for row in db.execute("SELECT metric,value FROM commercial_usage_sequences ORDER BY metric")]
        return hashlib.sha256(
            canonical_json(
                {
                    "commercial_meta": meta,
                    "commercial_nonces": nonces,
                    "commercial_receipts": receipts,
                    "commercial_usage_sequences": usage,
                }
            )
        ).hexdigest()

    def delete(self, key: str) -> None:
        with self._connect() as db:
            db.execute("DELETE FROM commercial_meta WHERE key=?", (str(key),))

    def apply_portal_artifact_trust_update(self, command: Mapping[str, Any]) -> dict[str, Any]:
        """Atomically apply one Portal trust revision and remember its idempotency."""
        update = validate_portal_artifact_trust_update(command)
        fingerprint = hashlib.sha256(canonical_json(update)).hexdigest()
        command_id = update["command_id"]
        idempotency_key = update["idempotency_key"]
        with self._connect(timeout=30) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT value FROM commercial_meta WHERE key=?", ("portal_artifact_trust_updates_v1",)).fetchone()
            history = json.loads(row[0]) if row else {}
            if not isinstance(history, dict):
                raise ValueError("portal_artifact_trust_update_state_invalid")
            for identity in (command_id, idempotency_key):
                previous = history.get(identity)
                if isinstance(previous, Mapping):
                    if previous.get("fingerprint") != fingerprint:
                        raise ValueError("portal_artifact_trust_update_idempotency_conflict")
                    replay = dict(previous.get("result") or {})
                    replay["idempotent"] = True
                    return replay

            current_row = db.execute("SELECT value FROM commercial_meta WHERE key=?", ("portal_artifact_trust_v1",)).fetchone()
            current = json.loads(current_row[0]) if current_row else None
            current_revision = 0
            current_digest = None
            if current is not None:
                current = validate_portal_artifact_trust(current, code="portal_artifact_trust_state_invalid")
                current_revision = int(current["trust_revision"])
                current_digest = str(current["trust_digest"])
            requested_revision = int(update["trust_revision"])
            requested_digest = str(update["trust_digest"])
            if requested_revision < current_revision:
                raise ValueError("portal_artifact_trust_revision_stale")
            if requested_revision == current_revision and current_digest != requested_digest:
                raise ValueError("portal_artifact_trust_revision_conflict")

            trust = {
                "schema": PORTAL_ARTIFACT_TRUST_SCHEMA,
                "contract_version": PORTAL_ARTIFACT_TRUST_CONTRACT_VERSION,
                "trust_domain": PORTAL_ARTIFACT_TRUST_DOMAIN,
                "trust_revision": requested_revision,
                "trust_digest": requested_digest,
                "keys": list(update["keys"]),
            }
            if current is None or requested_revision > current_revision:
                encoded_trust = json.dumps(trust, ensure_ascii=True, sort_keys=True)
                keys = {item["key_id"]: dict(item) for item in update["keys"]}
                writes = {
                    "portal_artifact_trust_v1": encoded_trust,
                    "portal_artifact_signing_keys": json.dumps(keys, ensure_ascii=True, sort_keys=True),
                    "portal_artifact_trust_revision": json.dumps(requested_revision),
                    "portal_artifact_trust_digest": json.dumps(requested_digest),
                    "portal_artifact_trust_domain": json.dumps(PORTAL_ARTIFACT_TRUST_DOMAIN),
                    "portal_artifact_trust_source": json.dumps("portal"),
                }
                for key, value in writes.items():
                    db.execute("INSERT INTO commercial_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
            result = {"status": "succeeded", "trust_revision": requested_revision, "trust_digest": requested_digest, "idempotent": current is not None and requested_revision == current_revision}
            record = {"fingerprint": fingerprint, "result": result}
            history[command_id] = record
            history[idempotency_key] = record
            db.execute("INSERT INTO commercial_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", ("portal_artifact_trust_updates_v1", json.dumps(history, ensure_ascii=True, sort_keys=True)))
        return result

    @staticmethod
    def _inventory_state_record(raw: object) -> dict[str, Any]:
        if not isinstance(raw, Mapping):
            return {"schema": INVENTORY_STATE_SCHEMA, "installations": {}}
        installations = raw.get("installations")
        return {
            "schema": INVENTORY_STATE_SCHEMA,
            "installations": dict(installations) if isinstance(installations, Mapping) else {},
        }

    def inventory_revision(self, installation_id: str) -> int:
        """Read the durable per-installation inventory revision."""
        raw = self.get("commercial_inventory_state_v1")
        state = self._inventory_state_record(raw)
        record = state["installations"].get(str(installation_id))
        if isinstance(record, Mapping):
            value = record.get("snapshot_revision", record.get("revision", 0))
            if isinstance(value, int) and not isinstance(value, bool):
                return max(0, value)
            try:
                return max(0, int(value or 0))
            except (TypeError, ValueError):
                return 0
        legacy = self.get("commercial_inventory_revision")
        try:
            return max(0, int(legacy or 0))
        except (TypeError, ValueError):
            return 0

    def prepare_inventory_snapshot(self, *, installation_id: str, inventory: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        """Atomically assign a monotonic revision to changed durable inventory."""
        installation = str(installation_id)
        with self._connect(timeout=30) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT value FROM commercial_meta WHERE key=?", ("commercial_inventory_state_v1",)).fetchone()
            state = self._inventory_state_record(json.loads(row[0]) if row else None)
            installations = state["installations"]
            previous = installations.get(installation)
            previous = dict(previous) if isinstance(previous, Mapping) else {}
            raw_revision = previous.get("snapshot_revision", previous.get("revision", 0))
            try:
                if isinstance(raw_revision, bool):
                    raise ValueError
                revision = int(raw_revision or 0)
            except (TypeError, ValueError):
                raise ValueError("commercial_inventory_state_invalid")
            if revision < 0 or revision > MAX_SAFE_INVENTORY_REVISION:
                raise ValueError("commercial_inventory_state_invalid")
            previous_hash = str(previous.get("durable_hash") or "")
            if previous_hash and not _valid_inventory_hash(previous_hash):
                raise ValueError("commercial_inventory_state_invalid")
            if revision > 0 and not previous_hash and not isinstance(previous.get("durable_snapshot"), Mapping):
                raise ValueError("commercial_inventory_state_invalid")

            candidate = dict(inventory)
            candidate["snapshot_revision"] = str(revision)
            candidate_hash = inventory_durable_hash(candidate)
            if previous_hash:
                changed = previous_hash != candidate_hash
            elif isinstance(previous.get("durable_snapshot"), Mapping):
                changed = inventory_durable_hash(previous["durable_snapshot"]) != candidate_hash
            else:
                # Existing 1.5.254 state has revision=0 but no durable hash.
                # A one-time bump makes the first post-upgrade publication
                # unambiguously newer without relying on volatile fields.
                changed = True
            if changed:
                if revision == MAX_SAFE_INVENTORY_REVISION:
                    raise ValueError("commercial_inventory_revision_exhausted")
                revision += 1
                candidate["snapshot_revision"] = str(revision)
                candidate_hash = inventory_durable_hash(candidate)

            durable_snapshot = canonical_inventory_content(candidate)
            record = {
                "schema": INVENTORY_STATE_SCHEMA,
                "snapshot_revision": revision,
                "durable_hash": candidate_hash,
                "durable_snapshot": durable_snapshot,
                "last_published": previous.get("last_published"),
                "last_acknowledged": previous.get("last_acknowledged"),
            }
            installations[installation] = record
            state["installations"] = installations
            encoded = json.dumps(state, ensure_ascii=True, sort_keys=True)
            db.execute(
                "INSERT INTO commercial_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                ("commercial_inventory_state_v1", encoded),
            )
            db.execute(
                "INSERT INTO commercial_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                ("commercial_inventory_revision", json.dumps(revision)),
            )
        return candidate, record

    def rebase_inventory_revision(self, *, installation_id: str, inventory: Mapping[str, Any], latest_snapshot_revision: int) -> bool:
        """CAS a rejected snapshot above the authenticated Portal head, preserving facts."""
        if not _safe_inventory_revision_head(latest_snapshot_revision):
            return False
        try:
            rejected_revision = int(inventory.get("snapshot_revision"))
        except (TypeError, ValueError):
            return False
        rejected_hash = inventory_durable_hash(inventory)
        with self._connect(timeout=30) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT value FROM commercial_meta WHERE key=?", ("commercial_inventory_state_v1",)).fetchone()
            state = self._inventory_state_record(json.loads(row[0]) if row else None)
            record = state["installations"].get(str(installation_id))
            if not isinstance(record, Mapping) or record.get("snapshot_revision") != rejected_revision or record.get("durable_hash") != rejected_hash:
                return False
            snapshot = record.get("durable_snapshot")
            if not isinstance(snapshot, Mapping) or inventory_durable_hash(snapshot) != rejected_hash:
                return False
            revision = max(rejected_revision, latest_snapshot_revision) + 1
            if revision > MAX_SAFE_INVENTORY_REVISION or rejected_revision < 1:
                return False
            snapshot = dict(snapshot)
            snapshot["snapshot_revision"] = str(revision)
            record = {**record, "snapshot_revision": revision, "durable_hash": inventory_durable_hash(snapshot), "durable_snapshot": snapshot, "last_published": None, "last_acknowledged": None}
            state["installations"][str(installation_id)] = record
            db.execute(
                "INSERT INTO commercial_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                ("commercial_inventory_state_v1", json.dumps(state, ensure_ascii=True, sort_keys=True)),
            )
            db.execute(
                "INSERT INTO commercial_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                ("commercial_inventory_revision", json.dumps(revision)),
            )
        return True

    def acknowledge_inventory(self, *, installation_id: str, inventory: Mapping[str, Any]) -> bool:
        """Pin the last successfully published inventory without regressing state."""
        installation = str(installation_id)
        durable_hash = inventory_durable_hash(inventory)
        try:
            revision = int(inventory.get("snapshot_revision") or 0)
        except (TypeError, ValueError):
            return False
        with self._connect(timeout=30) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT value FROM commercial_meta WHERE key=?", ("commercial_inventory_state_v1",)).fetchone()
            state = self._inventory_state_record(json.loads(row[0]) if row else None)
            record = state["installations"].get(installation)
            try:
                record_revision = int(record.get("snapshot_revision") or -1) if isinstance(record, Mapping) else -1
            except (TypeError, ValueError):
                return False
            if not isinstance(record, Mapping) or str(record.get("durable_hash") or "") != durable_hash or record_revision != revision:
                return False
            next_record = dict(record)
            pin = {"durable_hash": durable_hash, "snapshot_revision": revision}
            next_record["last_published"] = pin
            next_record["last_acknowledged"] = pin
            state["installations"][installation] = next_record
            db.execute(
                "INSERT INTO commercial_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                ("commercial_inventory_state_v1", json.dumps(state, ensure_ascii=True, sort_keys=True)),
            )
        return True

    @property
    def portal_enrollment_enabled(self) -> bool:
        """Whether the independent Portal enrollment is locally usable.

        This is deliberately unrelated to the corporate MCC configuration or
        profile. The Portal lane has its own credential and host binding.
        """
        if self.get("identity_kind") == "dns":
            try:
                coordinate = portal_state_identity(self)
            except ValueError:
                return False
            installations = self.get("installation_ids")
            bound = isinstance(installations, dict) and bool(installations)
            if self.get("ownership") != "sales_snap_managed":
                bound = bound and bool(installations.get(coordinate["local_identity"]))
            return bool(self.get("portal_agent_credential") and self.get("agent_id") and self.get("commercial_key_id") and bound) and not self.get("host_fingerprint")
        return bool(self.get("portal_agent_credential")) and self.get("host_fingerprint") == _host_fingerprint()

    @property
    def commercial_enabled(self) -> bool:
        """Backward-compatible alias for the Portal enrollment state."""
        return self.portal_enrollment_enabled

    def remember_nonce(self, nonce: str, now: float) -> bool:
        with self._connect() as db:
            try:
                db.execute("INSERT INTO commercial_nonces(nonce,seen_at) VALUES(?,?)", (nonce, now))
                return True
            except sqlite3.IntegrityError:
                return False

    def next_usage_sequence(self, metric: str) -> int:
        with self._connect() as db:
            row = db.execute("SELECT value FROM commercial_usage_sequences WHERE metric=?", (metric,)).fetchone()
            value = int(row[0]) + 1 if row else 0
            db.execute("INSERT INTO commercial_usage_sequences(metric,value) VALUES(?,?) ON CONFLICT(metric) DO UPDATE SET value=excluded.value", (metric, value))
        return value


class PortalClient:
    def __init__(self, state: CommercialState, *, timeout_sec: int = 35, activation_transport: Any = None):
        self.state = state
        self.timeout_sec = max(1, min(60, int(timeout_sec)))
        self.activation_transport = activation_transport

    def _request(self, method: str, path: str, payload: dict[str, Any] | None = None, *, idempotency_key: str | None = None, extra_headers: Mapping[str, str] | None = None) -> dict[str, Any]:
        base = str(self.state.get("portal_api_base") or "").rstrip("/")
        if not base or not self.state.get("portal_agent_credential"):
            raise RuntimeError("commercial_portal_not_activated")
        _require_https(base)
        body = None if payload is None else canonical_json(payload)
        headers = {"Authorization": "Bearer " + str(self.state.get("portal_agent_credential")), "X-Portal-Contract": CONTRACT, "X-Request-Id": _b64(os.urandom(16)), "User-Agent": PORTAL_USER_AGENT}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        if extra_headers:
            headers.update({str(k): str(v) for k, v in extra_headers.items()})
        headers["User-Agent"] = PORTAL_USER_AGENT
        req = request.Request(base + "/" + path.lstrip("/"), data=body, headers=headers, method=method)
        try:
            with _portal_urlopen(req, timeout=self.timeout_sec, context=ssl.create_default_context()) as response:
                raw = response.read(2 * 1024 * 1024 + 1)
        except HTTPError as exc:
            raise _portal_http_error_from_exception(stage="portal.request", exc=exc) from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise _portal_transport_error(stage="portal.request") from exc
        if len(raw) > 2 * 1024 * 1024:
            raise CommercialPortalError(stage="portal.request", code="commercial_portal_response_too_large")
        try:
            return json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CommercialPortalError(stage="portal.request", code="commercial_portal_response_invalid") from exc

    def ack_job(self, *, job_id: str, installation_id: str, status: str, reason: str | None, idempotency_key: str) -> dict[str, Any]:
        agent_id = str(self.state.get("agent_id") or "")
        payload = {"schema": "portal-mcd-job-ack-v1", "contract_version": CONTRACT_VERSION, "job_id": job_id, "installation_id": installation_id, "status": status, "reason": reason, "idempotency_key": idempotency_key}
        return self._request("POST", f"agents/{agent_id}/jobs/{job_id}/ack", payload, idempotency_key=idempotency_key)

    def pull_job(self, *, installation_id: str, cursor: str = "", wait_seconds: int = 25, limit: int = 1) -> dict[str, Any] | None:
        """Poll the exact outbound-only Portal channel and normalize one command.

        ``limit`` remains accepted for the v2 worker API, but the Stage2 poll
        contract intentionally returns a bounded command list whose processing
        and cursor advancement are controlled by MCD.
        """
        agent_id = str(self.state.get("agent_id") or "")
        request_states = self.state.get("commercial_portal_poll_requests_v1")
        request_state = request_states.get(str(installation_id)) if isinstance(request_states, Mapping) else None
        if request_state is None and self.state.get("ownership") != "sales_snap_managed" and len(self.state.get("installation_ids") or {}) <= 1:
            request_state = self.state.get("commercial_portal_poll_request")
        if not isinstance(request_state, dict) or str(request_state.get("cursor") or "") != str(cursor or ""):
            request_state = {"request_id": _b64(os.urandom(16)), "idempotency_key": _b64(os.urandom(16)), "cursor": str(cursor or "")}
            request_states = dict(request_states) if isinstance(request_states, Mapping) else {}
            request_states[str(installation_id)] = request_state
            self.state.put("commercial_portal_poll_requests_v1", request_states)
        binding = {
            "agent_id": agent_id,
            "installation_id": str(installation_id),
            **portal_state_identity(self.state, installation_id=str(installation_id)),
            "commercial_key_id": str(self.state.get("commercial_key_id") or ""),
        }
        transport = self.state.get("commercial_portal_transport_v1")
        retry_after = float(transport.get("retry_after") or 0.0) if isinstance(transport, dict) else 0.0
        backoff_ms = max(0, min(PORTAL_MCD_MAX_BACKOFF_MS, int(max(0.0, retry_after - time.time()) * 1000)))
        payload = build_portal_mcd_poll_request(
            request_id=str(request_state["request_id"]),
            idempotency_key=str(request_state["idempotency_key"]),
            binding=binding,
            cursor=cursor or None,
            wait_ms=max(0, min(PORTAL_MCD_MAX_LONG_POLL_MS, int(wait_seconds) * 1000)),
            backoff_ms=backoff_ms,
        )
        result = self._request("POST", f"agents/{agent_id}/installations/{installation_id}/poll", payload, idempotency_key=str(request_state["idempotency_key"]))
        try:
            verified = verify_portal_mcd_poll_response(
                result,
                expected_request_id=str(request_state["request_id"]),
                expected_idempotency_key=str(request_state["idempotency_key"]),
                expected_binding=binding,
            )
        except ValueError as exc:
            code = str(exc)
            if not re.fullmatch(r"[a-z0-9_]{1,120}", code):
                code = "portal_mcd_poll_response_invalid"
            raise CommercialPortalError(stage="poll.response_validation", code=code, retryable=False) from exc
        request_states = self.state.get("commercial_portal_poll_requests_v1")
        if isinstance(request_states, Mapping):
            request_states = dict(request_states)
            request_states.pop(str(installation_id), None)
            self.state.put("commercial_portal_poll_requests_v1", request_states)
        elif self.state.get("ownership") != "sales_snap_managed" and len(self.state.get("installation_ids") or {}) <= 1:
            self.state.put("commercial_portal_poll_request", None)
        retry_after_ms = int(verified["retry_after_ms"])
        self.state.put("commercial_portal_server_retry_after", time.time() + (retry_after_ms / 1000.0))
        commands = verified["commands"]
        if not commands:
            # Poll/lease is observational. The local ACK cursor advances only
            # after the worker has delivered contiguous command receipts.
            return None
        delivery_cursors = [
            int(command["delivery_cursor"])
            for command in commands
            if isinstance(command.get("delivery_cursor"), int) and not isinstance(command.get("delivery_cursor"), bool)
        ]
        cursor_next = str(delivery_cursors[-1]) if len(delivery_cursors) == len(commands) else verified["next_cursor"]
        return {"cursor": cursor_next, "commands": commands}

    def download_artifact(self, *, path: str, grant: str, expected_size: int) -> bytes:
        base = str(self.state.get("portal_api_base") or "").rstrip("/")
        if not base or not self.state.get("portal_agent_credential"):
            raise RuntimeError("commercial_portal_not_activated")
        _require_https(base)
        expected = int(expected_size)
        if expected < 0 or expected > MAX_ARTIFACT_BYTES:
            raise ValueError("commercial_artifact_size_invalid")
        artifact_path = str(path or "")
        parsed_path = urlsplit(artifact_path)
        if (not artifact_path or "\x00" in artifact_path or parsed_path.scheme
                or parsed_path.netloc or parsed_path.query or parsed_path.fragment):
            raise ValueError("commercial_artifact_path_invalid")
        if artifact_path.startswith("/"):
            parsed_base = urlsplit(base)
            artifact_url = urlunsplit(
                (parsed_base.scheme, parsed_base.netloc, artifact_path, "", "")
            )
        else:
            artifact_url = base + "/" + artifact_path
        req = request.Request(artifact_url, headers={"Authorization": "Bearer " + str(self.state.get("portal_agent_credential")), "X-Portal-Contract": CONTRACT, "X-Portal-Artifact-Grant": grant, "User-Agent": PORTAL_USER_AGENT}, method="GET")
        try:
            with _portal_urlopen(req, timeout=self.timeout_sec, context=ssl.create_default_context()) as response:
                body = response.read(expected + 1)
        except HTTPError as exc:
            raise _portal_http_error(stage="artifact.download", status=exc.code) from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise _portal_transport_error(stage="artifact.download") from exc
        if len(body) != expected:
            raise CommercialPortalError(stage="artifact.download", code="commercial_artifact_size_mismatch")
        return body

    def resolve_mautic_upgrade_scenario(
        self,
        *,
        installation_id: str,
        instance_uid: str,
        source_version: str,
    ) -> dict[str, Any]:
        """Resolve the current Mautic upgrade scenario without carrying it in the command.

        The Portal/MCC side returns only the exact catalog binding.  MCD still
        owns artifact retrieval, validation and execution; this request is a
        catalog lookup, not an upgrade operation.
        """
        agent_id = str(self.state.get("agent_id") or "")
        installation = str(installation_id or "").strip()
        uid = str(instance_uid or "").strip()
        source = str(source_version or "").strip()
        if not agent_id or not installation or not uid or not source:
            raise ValueError("commercial_mautic_upgrade_scenario_resolution_input_invalid")
        payload = {
            "schema": "portal-mcd-mautic-upgrade-scenario-resolve-request-v1",
            "contract_version": "1.0",
            "operation": "mautic-upgrade",
            "instance_uid": uid,
            "source_version": source,
        }
        return self._request(
            "POST",
            f"agents/{quote(agent_id, safe='')}/installations/{quote(installation, safe='')}/scenarios/resolve",
            payload,
            idempotency_key=f"mautic-upgrade-scenario:{uid}:{source}",
        )

    def command_state(self, *, installation_id: str, command_id: str) -> dict[str, Any]:
        agent_id = str(self.state.get("agent_id") or "")
        parts = [quote(value, safe="") for value in (agent_id, installation_id, command_id)]
        return self._request("GET", f"agents/{parts[0]}/installations/{parts[1]}/commands/{parts[2]}/state", extra_headers={"Cache-Control": "no-cache"})

    def send_receipt(self, payload: dict[str, Any], *, installation_id: str | None = None) -> dict[str, Any]:
        agent_id = str(self.state.get("agent_id") or "")
        payload = dict(payload)
        payload.pop("agent_signature", None)
        installation = str(installation_id or payload.get("installation_id") or self.state.get("commercial_active_installation_id") or "")
        adopt_schema = {"portal-mcd-command-noop-receipt-v1", "portal-mcd-command-receipt-v1", "portal-mcd-connection-state-v1"}
        if str(payload.get("schema") or "") in adopt_schema:
            if not installation:
                raise RuntimeError("commercial_installation_id_missing")
            path = f"agents/{agent_id}/installations/{installation}/adopt-receipts"
        else:
            path = f"agents/{agent_id}/receipts"
        if payload.get("schema") in {"portal-mcd-generic-stage-receipt-v1", "portal-mcd-generic-terminal-receipt-v1"}:
            idempotency_key = f"{payload.get('job_id')}:{payload.get('sequence')}"
        else:
            idempotency_key = str(payload.get("idempotency_key") or payload.get("job_id") or "")
        return self._request("POST", path, payload, idempotency_key=idempotency_key)

    def send_capability_inventory(self, *, installation_id: str, inventory: Mapping[str, Any]) -> dict[str, Any]:
        """Publish the latest declared generic primitive inventory."""
        agent_id = str(self.state.get("agent_id") or "")
        payload = dict(inventory)
        request_id = str(payload.get("request_id") or "")
        if not agent_id or not installation_id or not request_id:
            raise ValueError("commercial_capability_inventory_identity_missing")
        return self._request(
            "POST",
            f"agents/{agent_id}/installations/{installation_id}/capabilities",
            payload,
            idempotency_key=request_id,
        )

    def download_generic_artifact(self, *, digest: str, expected_size: int) -> bytes:
        """Download a Portal generic artifact using the existing commercial key."""
        normalized = str(digest or "").lower()
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", normalized):
            raise ValueError("commercial_generic_artifact_digest_invalid")
        expected = int(expected_size)
        if expected <= 0 or expected > MAX_ARTIFACT_BYTES:
            raise ValueError("commercial_generic_artifact_size_invalid")
        agent_id = str(self.state.get("agent_id") or "")
        base = str(self.state.get("portal_api_base") or "").rstrip("/")
        if not agent_id or not base or not self.state.get("portal_agent_credential"):
            raise RuntimeError("commercial_portal_not_activated")
        _require_https(base)
        path = f"self-hosted/artifacts/{quote(normalized, safe='')}"
        headers = {"Authorization": "Bearer " + str(self.state.get("portal_agent_credential")), "X-Portal-Contract": CONTRACT, "X-Content-Digest": normalized, "User-Agent": PORTAL_USER_AGENT}
        req = request.Request(base + "/" + path, headers=headers, method="GET")
        try:
            with _portal_urlopen(req, timeout=self.timeout_sec, context=ssl.create_default_context()) as response:
                body = response.read(expected + 1)
        except HTTPError as exc:
            raise _portal_http_error(stage="generic_artifact.download", status=exc.code) from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise _portal_transport_error(stage="generic_artifact.download") from exc
        if len(body) != expected:
            raise CommercialPortalError(stage="generic_artifact.download", code="commercial_generic_artifact_size_mismatch")
        if hashlib.sha256(body).hexdigest() != normalized[7:]:
            raise CommercialPortalError(stage="generic_artifact.download", code="commercial_generic_artifact_digest_mismatch")
        return body

    def _commercial_binding(self, installation_id: str) -> dict[str, str]:
        return {
            "agent_id": str(self.state.get("agent_id") or ""),
            "installation_id": str(installation_id),
            **portal_state_identity(self.state, installation_id=str(installation_id)),
            "commercial_key_id": str(self.state.get("commercial_key_id") or ""),
        }

    def adopt(self, *, installation_id: str, inventory: Mapping[str, Any], request_id: str | None = None, idempotency_key: str | None = None) -> dict[str, Any]:
        request_id = str(request_id or _b64(os.urandom(16)))
        idempotency_key = str(idempotency_key or _b64(os.urandom(16)))
        unsigned_inventory = dict(inventory)
        # Adopt/inventory are authenticated by the existing commercial API
        # credential over HTTPS. Agent Ed25519 signatures are deliberately not
        # part of this wire envelope.
        unsigned_inventory.pop("agent_signature", None)
        body = {"schema": "portal-mcd-adopt-request-v1", "contract_version": PORTAL_MCD_ADOPT_CONTRACT_VERSION, "request_id": request_id, "idempotency_key": idempotency_key, "binding": self._commercial_binding(installation_id), "inventory": unsigned_inventory}
        response = self._request("POST", f"agents/{body['binding']['agent_id']}/installations/{installation_id}/adopt", body, idempotency_key=idempotency_key)
        return verify_portal_mcd_attach_response(
            response,
            expected_request_id=request_id,
            expected_idempotency_key=idempotency_key,
            expected_binding=body["binding"],
        )

    def send_inventory(self, *, installation_id: str, inventory: Mapping[str, Any], request_id: str | None = None, idempotency_key: str | None = None) -> dict[str, Any]:
        request_id = str(request_id or inventory.get("request_id") or _b64(os.urandom(16)))
        idempotency_key = str(idempotency_key or request_id)
        unsigned_inventory = dict(inventory)
        unsigned_inventory.pop("agent_signature", None)
        body = {"request_id": request_id, "idempotency_key": idempotency_key, "binding": self._commercial_binding(installation_id), "inventory": unsigned_inventory}
        return self._request("POST", f"agents/{body['binding']['agent_id']}/installations/{installation_id}/inventory", body, idempotency_key=idempotency_key)

    def _activation_request(self, base_url: str, payload: dict[str, Any]) -> dict[str, Any]:
        if self.activation_transport is not None:
            return dict(self.activation_transport(base_url, payload))
        _require_https(base_url)
        body = canonical_json(payload)
        headers = {"Content-Type": "application/json", "X-Portal-Contract": CONTRACT, "X-Request-Id": _b64(os.urandom(16)), "Idempotency-Key": payload["idempotency_key"], "User-Agent": PORTAL_USER_AGENT}
        req = request.Request(base_url.rstrip("/") + "/api/v1/commercial/activations/redeem", data=body, headers=headers, method="POST")
        try:
            with _portal_urlopen(req, timeout=self.timeout_sec, context=ssl.create_default_context()) as response:
                raw = response.read(2 * 1024 * 1024 + 1)
        except HTTPError as exc:
            raise _portal_http_error(stage="activation", status=exc.code) from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise _portal_transport_error(stage="activation") from exc
        if len(raw) > 2 * 1024 * 1024:
            raise CommercialPortalError(stage="activation", code="commercial_activation_response_too_large")
        try:
            return json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CommercialPortalError(stage="activation", code="commercial_activation_response_invalid") from exc

    def activate(self, base_url: str, activation_code: str, agent_version: str) -> dict[str, Any]:
        _require_https(base_url)
        host_fingerprint = _host_fingerprint()
        machine = platform.machine().lower()
        normalized_platform = "linux-arm64" if machine in {"aarch64", "arm64"} else "linux-amd64" if machine in {"x86_64", "amd64"} else "linux-" + machine
        payload = {"schema": "portal-mcd-activation-request-v1", "contract_version": CONTRACT_VERSION, "activation_code": activation_code, "agent": {"host_fingerprint": host_fingerprint, "agent_version": agent_version, "platform": normalized_platform}, "supported_contract_versions": [CONTRACT_VERSION], "idempotency_key": _b64(os.urandom(16))}
        result = self._activation_request(base_url, payload)
        if result.get("schema") != "portal-mcd-activation-response-v1" or result.get("contract_version") != CONTRACT_VERSION:
            raise CommercialPortalError(stage="activation", code="commercial_activation_response_schema_invalid")
        if not result.get("agent_id") or not result.get("agent_credential") or not isinstance(result.get("portal"), dict):
            raise CommercialPortalError(stage="activation", code="commercial_activation_response_fields_invalid")
        # Portal activation is authenticated by the HTTPS API credential and
        # host binding.  Legacy artifact-trust fields, including signing-key
        # material, are intentionally ignored.  Artifact integrity is checked
        # later by exact size/SHA-256 after authenticated HTTPS download.
        commercial_key = result.get("commercial_key") or result.get("commercial_key_metadata")
        updates: dict[str, Any] = {
            "portal_api_base": base_url.rstrip("/") + "/api/v1/commercial",
            "portal_agent_credential": result["agent_credential"],
            "agent_id": result["agent_id"],
            "host_fingerprint": host_fingerprint,
        }
        if isinstance(commercial_key, dict) and commercial_key.get("commercial_key_id"):
            updates["commercial_key_id"] = str(commercial_key["commercial_key_id"])
            updates["commercial_key_metadata"] = _public_commercial_key_metadata(commercial_key)
        elif result.get("commercial_key_id"):
            updates["commercial_key_id"] = str(result["commercial_key_id"])
        self.state.put_many(updates, delete_keys=("portal_job_signing_keys",))
        return {"status": "activated", "agent_id": result["agent_id"], "contract_version": CONTRACT_VERSION}

    def register_installation(self, *, local_identity: str, display_name: str, mautic_version: str, application_root_fingerprint: str, activation_state: str = "passive") -> dict[str, Any]:
        agent_id = str(self.state.get("agent_id") or "")
        if not agent_id or activation_state not in {"passive", "active"}:
            raise ValueError("commercial_installation_request_invalid")
        from mcd_agent.commercial_capabilities import build_capability_manifest
        payload = {"schema": "portal-mcd-installation-register-request-v1", "contract_version": CONTRACT_VERSION, "installation": {"local_identity": local_identity, "display_name": display_name, "mautic_version": mautic_version, "application_root_fingerprint": application_root_fingerprint, "activation_state": activation_state, "capability_manifest": build_capability_manifest(agent_version=str(self.state.get("agent_version") or "runtime"))}}
        request_fingerprint = hashlib.sha256(canonical_json({k: v for k, v in payload.items() if k != "idempotency_key"})).hexdigest()
        requests = self.state.get("installation_requests") or {}
        previous = requests.get(local_identity) if isinstance(requests, dict) else None
        if isinstance(previous, dict) and previous.get("fingerprint") != request_fingerprint:
            raise ValueError("commercial_installation_idempotency_conflict")
        idempotency_key = str(previous.get("idempotency_key")) if isinstance(previous, dict) else _b64(os.urandom(16))
        payload["idempotency_key"] = idempotency_key
        requests = dict(requests) if isinstance(requests, dict) else {}
        requests[local_identity] = {"fingerprint": request_fingerprint, "idempotency_key": idempotency_key}
        self.state.put("installation_requests", requests)
        result = self._request("POST", f"agents/{agent_id}/installations", payload, idempotency_key=idempotency_key)
        if result.get("schema") != "portal-mcd-installation-register-response-v1" or result.get("contract_version") != CONTRACT_VERSION or not result.get("installation_id"):
            raise RuntimeError("commercial_installation_response_invalid")
        installation_ids = self.state.get("installation_ids")
        installation_ids = dict(installation_ids) if isinstance(installation_ids, dict) else {}
        installation_ids[local_identity] = str(result["installation_id"])
        self.state.put("installation_ids", installation_ids)
        # Keep the operator-supplied Portal identity durable. Inventory
        # publication must not reconstruct it from a host-derived instance
        # UID or hostname after a restart.
        metadata = self.state.get("commercial_installation_metadata")
        metadata = dict(metadata) if isinstance(metadata, dict) else {}
        metadata[str(local_identity)] = {
            "local_identity": str(local_identity),
            "display_name": str(display_name),
            "mautic_version": str(mautic_version),
            "application_root_fingerprint": str(application_root_fingerprint),
        }
        self.state.put("commercial_installation_metadata", metadata)
        self.state.delete("portal_job_signing_keys")
        return result

    def register_host(self, *, local_identity: str, display_name: str) -> dict[str, Any]:
        """Register the host/MCD binding before any Mautic instance exists."""
        identity = _require_contract_string(local_identity, "commercial_host_identity_invalid")
        name = _require_contract_string(display_name, "commercial_host_display_name_invalid")
        agent_id = _require_contract_string(self.state.get("agent_id"), "commercial_host_agent_missing")
        requests = self.state.get("host_registration_requests")
        requests = dict(requests) if isinstance(requests, Mapping) else {}
        previous = requests.get(identity)
        fingerprint = hashlib.sha256(canonical_json({"local_identity": identity, "display_name": name})).hexdigest()
        if isinstance(previous, Mapping) and str(previous.get("fingerprint") or "") != fingerprint:
            raise ValueError("commercial_host_registration_idempotency_conflict")
        idempotency_key = str(previous.get("idempotency_key")) if isinstance(previous, Mapping) else _b64(os.urandom(16))
        payload = {
            "schema": "portal-mcd-host-register-request-v1",
            "contract_version": CONTRACT_VERSION,
            "registration_kind": "host",
            "idempotency_key": idempotency_key,
            "host": {"local_identity": identity, "display_name": name},
        }
        requests[identity] = {"fingerprint": fingerprint, "idempotency_key": idempotency_key}
        self.state.put("host_registration_requests", requests)
        result = self._request("POST", f"agents/{agent_id}/installations", payload, idempotency_key=idempotency_key)
        installation = result.get("installation")
        connection = result.get("connection")
        if (
            result.get("schema") != "portal-mcd-host-register-response-v1"
            or result.get("contract_version") != CONTRACT_VERSION
            or result.get("registration_kind") != "host"
            or not isinstance(installation, Mapping)
            or not isinstance(connection, Mapping)
            or not installation.get("id")
            or str(installation.get("agent_id") or "") != agent_id
            or str(installation.get("local_identity") or "") != identity
            or str(installation.get("display_name") or "") != name
            or installation.get("status") != "passive"
            or connection.get("status") != "active"
            or connection.get("channel_contract") != CONTRACT_VERSION
            or connection.get("last_inventory_revision") is not None
        ):
            raise RuntimeError("commercial_host_registration_response_invalid")
        installation_id = str(installation["id"])
        installation_ids = self.state.get("installation_ids")
        installation_ids = dict(installation_ids) if isinstance(installation_ids, Mapping) else {}
        existing = installation_ids.get(identity)
        if existing and str(existing) != installation_id:
            raise ValueError("commercial_host_registration_identity_conflict")
        installation_ids[identity] = installation_id
        metadata = self.state.get("commercial_installation_metadata")
        metadata = dict(metadata) if isinstance(metadata, Mapping) else {}
        metadata[identity] = {
            "registration_kind": "host",
            "local_identity": identity,
            "display_name": name,
        }
        self.state.put_many(
            {
                "installation_ids": installation_ids,
                "commercial_installation_metadata": metadata,
                "host_registration_requests": requests,
            },
            delete_keys=("portal_job_signing_keys",),
        )
        return result

    def send_usage(self, *, installation_id: str, metric: str, observed_at: str, raw_value: int,
                   cadence_policy_seconds: int, evidence_ref: str, sequence: int,
                   sample_id: str, reset_type: str = "none") -> dict[str, Any]:
        """Send one immutable usage sample; retries must reuse sample_id/sequence."""
        agent_id = str(self.state.get("agent_id") or "")
        credential = str(self.state.get("portal_agent_credential") or "")
        if not agent_id or not credential or not installation_id:
            raise RuntimeError("commercial_usage_not_activated")
        if metric not in {"contact_count_current", "confirmed_successful_sends_cumulative"}:
            raise ValueError("commercial_usage_metric_invalid")
        if reset_type not in {"none", "counter_reset", "counter_wrap"}:
            raise ValueError("commercial_usage_reset_type_invalid")
        payload = {"schema": "portal-mcd-usage", "contract_version": 1, "agent_id": agent_id,
                   "installation_id": installation_id, "metric": metric, "observed_at": observed_at,
                   "sequence": max(0, int(sequence)), "sample_id": sample_id,
                   "raw_value": max(0, int(raw_value)), "reset_type": reset_type,
                   "cadence_policy_seconds": max(1, int(cadence_policy_seconds)), "evidence_ref": evidence_ref}
        body = canonical_json(payload)
        signature = "hmac-sha256=" + _b64(hmac.new(credential.encode(), body, hashlib.sha256).digest())
        path = f"agents/{agent_id}/installations/{installation_id}/usage"
        return self._request("POST", path, payload, idempotency_key=sample_id,
                             extra_headers={"X-Portal-Usage-Signature": signature})

