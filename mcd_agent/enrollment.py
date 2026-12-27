"""MCD -> MCC registration enrollment client.

The bootstrap endpoint is supplied by MCC for one registration attempt.  This
client deliberately accepts that exact URL, requires HTTPS, refuses redirects,
and validates the returned API URL/identity before the registration is
considered complete.  It never logs or returns the bearer credentials.
"""

from __future__ import annotations

import json
import re
import secrets
import ssl
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping
from urllib import error, request
from urllib.parse import quote, urlsplit


REQUEST_SCHEMA = "mcc-mcd-enrollment-v1"
RESPONSE_SCHEMA = "mcc-mcd-enrollment-response-v1"
EXPECTED_API_SUFFIX = "/api/v1/agent"
DEFAULT_TIMEOUT_SEC = 20
MAX_RESPONSE_BYTES = 128 * 1024
_PROOF_RE = re.compile(r"[A-Za-z0-9_-]{32,256}")
_API_HOST_RE = re.compile(
    r"[a-z0-9](?:[a-z0-9-]{0,55}[a-z0-9])?-[0-9a-hjkmnp-tv-z]{5}\.mcd-mcc\.link"
)


class EnrollmentError(ValueError):
    """Typed, secret-free enrollment failure."""

    def __init__(self, code: str, *, status: int | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.status = status


@dataclass(frozen=True)
class EnrollmentResult:
    registration_id: str
    host_uid: str
    agent_id: str
    generation: int
    api_url: str
    status: str
    mcc_origin: str = ""
    state_credential: str = field(default="", repr=False)
    catalog_credential: str = field(default="", repr=False)

    def safe_dict(self) -> dict[str, Any]:
        return {
            "schema": RESPONSE_SCHEMA,
            "status": self.status,
            "registration_id": self.registration_id,
            "host_uid": self.host_uid,
            "agent_id": self.agent_id,
            "generation": self.generation,
            "api_url": self.api_url,
        }


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *_args: Any, **_kwargs: Any) -> None:  # pragma: no cover - urllib dispatch
        return None


def _text(value: Any, field: str, *, max_length: int = 512) -> str:
    if not isinstance(value, str) or not value.strip():
        raise EnrollmentError(f"{field}_invalid")
    value = value.strip()
    if len(value) > max_length:
        raise EnrollmentError(f"{field}_invalid")
    return value


def _registration_uuid(registration_id: str) -> uuid.UUID:
    try:
        return uuid.UUID(registration_id)
    except (ValueError, AttributeError, TypeError):
        raise EnrollmentError("registration_id_invalid") from None


def expected_api_url(registration_id: str) -> str:
    registration_uuid = _registration_uuid(registration_id)
    return f"https://mcd-{registration_uuid.hex}.mcd-mcc.link{EXPECTED_API_SUFFIX}"


def project_api_url(api_hostname: str) -> str:
    if not _API_HOST_RE.fullmatch(api_hostname):
        raise EnrollmentError("enrollment_api_hostname_invalid")
    return f"https://{api_hostname}{EXPECTED_API_SUFFIX}"


def enroll_from_bootstrap(
    store: Any,
    *,
    credentials_input: Any,
    api_hostname: str,
    **options: Any,
) -> EnrollmentResult:
    """Provision the MCC caller bearer from a private stdin channel."""
    project_api_url(api_hostname)
    proof = credentials_input.read(258).removesuffix("\n")
    if not _PROOF_RE.fullmatch(proof):
        raise EnrollmentError("bootstrap_proof_invalid")
    store.check_registration_generation(options["host_uid"], options["generation"])
    token = secrets.token_urlsafe(48)
    result = enroll_with_mcc(
        **options,
        bootstrap_proof=proof,
        credential=token,
        api_hostname=api_hostname,
    )
    store.install_registration(result, token)
    return result


def expected_bootstrap_path(registration_id: str) -> str:
    registration_id = _text(registration_id, "registration_id")
    _registration_uuid(registration_id)
    return f"/api/v1/mcd-registrations/{quote(registration_id, safe='')}/enrollment"


def _validate_bootstrap_url(bootstrap_url: str, registration_id: str) -> str:
    value = _text(bootstrap_url, "bootstrap_url", max_length=2048)
    parsed = urlsplit(value)
    if (
        parsed.scheme.lower() != "https"
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.path != expected_bootstrap_path(registration_id)
    ):
        raise EnrollmentError("bootstrap_url_invalid")
    return value


def _request_payload(
    *,
    host_uid: str,
    agent_id: str,
    generation: int,
    credential: str,
) -> dict[str, Any]:
    host_uid = _text(host_uid, "host_uid")
    agent_id = _text(agent_id, "agent_id")
    credential = _text(credential, "credential", max_length=4096)
    if isinstance(generation, bool) or not isinstance(generation, int) or generation < 1:
        raise EnrollmentError("generation_invalid")
    return {
        "schema": REQUEST_SCHEMA,
        "host_uid": host_uid,
        "agent_id": agent_id,
        "generation": generation,
        "credential": credential,
    }


def enroll_with_mcc(
    *,
    bootstrap_url: str,
    bootstrap_proof: str,
    registration_id: str,
    host_uid: str,
    agent_id: str,
    generation: int,
    credential: str,
    api_hostname: str | None = None,
    timeout_sec: int = DEFAULT_TIMEOUT_SEC,
    opener: Callable[..., Any] | None = None,
    ssl_context: ssl.SSLContext | None = None,
) -> EnrollmentResult:
    """Enroll this MCD with MCC using the exact one-time bootstrap URL.

    ``opener`` and ``ssl_context`` are injectable only for isolated tests.  The
    normal path uses a verified HTTPS context and an opener that rejects all
    redirects, including redirects to a different host.
    """

    registration_id = _text(registration_id, "registration_id")
    bootstrap_url = _validate_bootstrap_url(bootstrap_url, registration_id)
    required_api_url = (
        project_api_url(api_hostname) if api_hostname is not None else expected_api_url(registration_id)
    )
    bootstrap_proof = _text(bootstrap_proof, "bootstrap_proof", max_length=4096)
    payload = _request_payload(
        host_uid=host_uid,
        agent_id=agent_id,
        generation=generation,
        credential=credential,
    )
    raw = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("utf-8")
    req = request.Request(
        bootstrap_url,
        data=raw,
        method="POST",
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {bootstrap_proof}",
            "User-Agent": "mcd-agent-enrollment-v1",
        },
    )
    if opener is None:
        handlers: list[Any] = [_NoRedirect()]
        if ssl_context is not None:
            handlers.append(request.HTTPSHandler(context=ssl_context))
        opener_obj = request.build_opener(*handlers)
        open_call = lambda: opener_obj.open(req, timeout=max(1, int(timeout_sec)))
    else:
        open_call = lambda: opener(req, timeout=max(1, int(timeout_sec)))
    try:
        response = open_call()
    except error.HTTPError as exc:
        if 300 <= int(exc.code) < 400:
            raise EnrollmentError("redirect_rejected", status=int(exc.code)) from None
        code = {
            403: "bootstrap_proof_invalid",
            409: "bootstrap_proof_consumed",
            410: "bootstrap_proof_expired",
        }.get(int(exc.code), "mcc_enrollment_http_error")
        raise EnrollmentError(code, status=int(exc.code)) from None
    except error.URLError:
        raise EnrollmentError("mcc_enrollment_transport_failed") from None
    except TimeoutError:
        raise EnrollmentError("mcc_enrollment_timeout") from None

    try:
        status_value = getattr(response, "status", None)
        if status_value is None:
            status_value = response.getcode()
        status = int(status_value)
        if 300 <= status < 400:
            raise EnrollmentError("redirect_rejected", status=status)
        if status != 200:
            raise EnrollmentError("mcc_enrollment_http_error", status=status)
        body = response.read(MAX_RESPONSE_BYTES + 1)
    except EnrollmentError:
        raise
    except (OSError, ValueError):
        raise EnrollmentError("mcc_enrollment_response_unreadable") from None
    finally:
        close = getattr(response, "close", None)
        if callable(close):
            close()
    if len(body) > MAX_RESPONSE_BYTES:
        raise EnrollmentError("mcc_enrollment_response_too_large")
    try:
        value = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise EnrollmentError("mcc_enrollment_response_invalid_json") from None
    if not isinstance(value, Mapping):
        raise EnrollmentError("mcc_enrollment_response_invalid")
    if value.get("schema") != RESPONSE_SCHEMA or value.get("status") != "enrolled":
        raise EnrollmentError("mcc_enrollment_response_schema_invalid")
    expected_host_uid = _text(host_uid, "host_uid")
    expected_agent_id = _text(agent_id, "agent_id")
    if value.get("registration_id") != registration_id:
        raise EnrollmentError("enrollment_registration_mismatch")
    if value.get("host_uid") != expected_host_uid or value.get("agent_id") != expected_agent_id:
        raise EnrollmentError("enrollment_identity_mismatch")
    if type(value.get("generation")) is not int or value["generation"] != generation:
        raise EnrollmentError("enrollment_generation_mismatch")
    api_url = _text(value.get("api_url"), "api_url", max_length=2048)
    parsed_api = urlsplit(api_url)
    if (
        api_url != required_api_url
        or parsed_api.scheme != "https"
        or parsed_api.query
        or parsed_api.fragment
        or parsed_api.username is not None
        or parsed_api.password is not None
    ):
        raise EnrollmentError("enrollment_api_url_invalid")
    state_credential = ""
    catalog_credential = ""
    if api_hostname is not None:
        project, mcdid = api_hostname.removesuffix(".mcd-mcc.link").rsplit("-", 1)
        if value.get("project") != project or value.get("mcdid") != mcdid:
            raise EnrollmentError("enrollment_address_binding_mismatch")
        state_credential = value.get("state_credential")
        if (
            not isinstance(state_credential, str)
            or not _PROOF_RE.fullmatch(state_credential)
            or state_credential in {bootstrap_proof, credential}
        ):
            raise EnrollmentError("enrollment_state_credential_invalid")
        candidate = value.get("catalog_credential")
        if candidate is not None:
            if (not isinstance(candidate, str) or not _PROOF_RE.fullmatch(candidate)
                    or candidate in {bootstrap_proof, credential, state_credential}):
                raise EnrollmentError("enrollment_catalog_credential_invalid")
            catalog_credential = candidate
    endpoint = urlsplit(bootstrap_url)
    return EnrollmentResult(
        registration_id=registration_id,
        host_uid=expected_host_uid,
        agent_id=expected_agent_id,
        generation=generation,
        api_url=api_url,
        status="enrolled",
        mcc_origin=f"https://{endpoint.netloc}",
        state_credential=state_credential,
        catalog_credential=catalog_credential,
    )
