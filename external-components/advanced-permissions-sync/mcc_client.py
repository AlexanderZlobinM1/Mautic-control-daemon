"""Send the Advanced Permissions provider's requests with the MCD registration."""

from __future__ import annotations

import json
from urllib import error, request
from urllib.parse import urlsplit

from cycle import MCC_SCHEMA, SyncError
from mcd_agent import __version__
from mcd_agent.api import registration_for_state
from mcd_agent.enrollment import _NoRedirect
from mcd_agent.mcc_transport import mcc_request

MAX_REPLY_BYTES = 2 * 1024 * 1024
PATH = "/api/v1/agent/synchronization"


def client(cfg, instance_uid: str, root: str):
    registration = registration_for_state(cfg.state_db_path)
    if not registration:
        raise SyncError("synchronization_registration_unavailable")
    origin = registration["mcc_origin"]
    url = urlsplit(origin)
    if (url.scheme != "https" or not url.hostname or url.username or url.password or url.path
            or url.query or url.fragment):
        raise SyncError("synchronization_origin_invalid")
    context = {key: registration[key] for key in ("host_uid", "agent_id", "generation")}
    context.update(instance_uid=instance_uid, root=root)

    def send(payload: dict) -> dict:
        current = registration_for_state(cfg.state_db_path)
        if not current or any(current.get(key) != registration.get(key) for key in (
                "host_uid", "agent_id", "generation", "mcc_origin", "state_credential")):
            raise SyncError("synchronization_registration_changed")
        # Context and origin are local facts. Callers supply only the operation data.
        data = json.dumps({**payload, **context}, ensure_ascii=False, allow_nan=False,
                          separators=(",", ":")).encode("utf-8")
        message = mcc_request(origin + PATH, data=data, method="POST", headers={
            "Authorization": f"Bearer {registration['state_credential']}",
            "Content-Type": "application/json", "X-MCD-Agent-Version": __version__,
        })
        try:
            with request.build_opener(_NoRedirect()).open(message, timeout=15) as response:
                raw = response.read(MAX_REPLY_BYTES + 1)
        except error.HTTPError as exc:
            code = exc.code
            exc.close()
            if code == 409:
                raise SyncError("synchronization_snapshot_changed") from exc
            raise SyncError("synchronization_mcc_rejected") from exc
        except OSError as exc:
            raise SyncError("synchronization_mcc_unavailable") from exc
        if len(raw) > MAX_REPLY_BYTES:
            raise SyncError("synchronization_mcc_response_too_large")
        try:
            result = json.loads(raw)
        except (UnicodeError, ValueError) as exc:
            raise SyncError("synchronization_mcc_response_invalid") from exc
        if not isinstance(result, dict) or result.get("schema") != MCC_SCHEMA:
            raise SyncError("synchronization_mcc_response_invalid")
        return result

    return send
