from __future__ import annotations

from pathlib import Path
from io import StringIO
from types import SimpleNamespace
import json
import threading
from unittest.mock import patch
from urllib import error, request

import pytest

from mcd_agent.api import (
    APIError,
    APIReceiptStore,
    APICredentialStore,
    MCDAPIServer,
    MCDAPIService,
    registration_for_state,
    registration_acme_hook,
    serve,
)
from mcd_agent import admin_user
from mcd_agent.enrollment import EnrollmentResult
from mcd_agent.enrollment import EnrollmentError, enroll_from_bootstrap, enroll_with_mcc, expected_api_url, expected_bootstrap_path
from mcd_agent.models import MauticInstall


def _config(tmp_path: Path) -> SimpleNamespace:
    return SimpleNamespace(
        agent_id="mcd-agent-fixture-001",
        config_file_path=str(tmp_path / "mcd.toml"),
        config_schema_version=2,
        config_customized=True,
        config_sha256="a" * 64,
        state_db_path=str(tmp_path / "state.db"),
        mcc_host_name="fixture-host",
        host_template=False,
        template_autopromote_on_clone=True,
        mcd_install_dir=str(tmp_path / "install"),
    )


def _service(tmp_path: Path) -> MCDAPIService:
    cfg = _config(tmp_path)
    return MCDAPIService(
        cfg,
        credentials=APICredentialStore(tmp_path / "auth.db"),
        receipts=APIReceiptStore(tmp_path / "receipts", state_db_path=cfg.state_db_path),
        health_provider=lambda: {
            "schema": "mcd-agent-health-v1", "status": "ok", "version": "fixture",
            "identity": {"host_uid": cfg.agent_id},
        },
        allow_fixture_enrollment=True,
    )


def test_registered_admin_reset_is_instance_bound_and_keeps_secret_out_of_receipts(tmp_path, monkeypatch):
    service = _service(tmp_path)
    host_uid = service.identity["host_uid"]
    unregistered, generation = service.credentials.issue_credential(
        host_uid=host_uid, capabilities=[admin_user.RESET_OPERATION],
    )
    path = "/api/v1/agent/operations"
    password_hash = "$2y$12$" + "a" * 53
    fields = {"username": "fixture", "email": "fixture@example.test",
              "first_name": "Test", "last_name": "User", "password_hash": password_hash}
    body = {"schema": "mcd-agent-operation-request-v1", "operation": admin_user.RESET_OPERATION,
            "operation_id": "reset-1", "idempotency_key": "reset-1", "run_id": "reset-1",
            "scope": {"host_uid": host_uid, "instance_uid": "instance.fixture"},
            "input": fields, "artifact_pins": []}
    with pytest.raises(APIError, match="admin_reset_requires_registered_controller"):
        service.request("POST", path, headers={"Authorization": f"Bearer {unregistered}"}, body=body)
    token = "registered-controller-fixture"
    service.credentials.install_registration(EnrollmentResult(
        "registration", host_uid, service.identity["agent_id"], generation + 1,
        "https://agent.example.test/api/v1/agent", "enrolled",
        "https://mcc.example.test", "state-token-fixture",
    ), token)
    headers = {"Authorization": f"Bearer {token}"}
    delivered = []
    calls = []

    def reset(cfg, **params):
        assert cfg is service.cfg
        assert params == {**fields, "root": None, "instance_uid": "instance.fixture"}
        calls.append(True)
        return {"action": "updated", "user": {"id": 17, "email": fields["email"]}}

    def post(_registration, callback, receipt, *, timeout):
        delivered.append((callback, dict(receipt)))
        return True, "fixture"

    monkeypatch.setattr(admin_user, "reset_admin_password", reset)
    monkeypatch.setattr("mcd_agent.api.post_registration_message", post)
    with pytest.raises(APIError, match="operation_schema_invalid"):
        service.request("POST", path, headers=headers, body={**body, "scope": {"instance_uid": "instance.fixture"}})
    with pytest.raises(APIError, match="host_binding_mismatch"):
        service.request("POST", path, headers=headers,
                        body={**body, "scope": {**body["scope"], "host_uid": "other-host"}})
    with pytest.raises(APIError, match="operation_schema_invalid"):
        service.request("POST", path, headers=headers,
                        body={**body, "input": {**fields, "password": "unaccepted-field"}})
    status, receipt = service.request("POST", path, headers=headers, body=body)
    assert status == 200 and receipt["status"] == "succeeded"
    assert receipt["result"] == {"action": "updated", "user_id": 17}
    assert service.request("POST", path, headers=headers, body=body) == (200, receipt)
    assert service.request("GET", "/api/v1/agent/receipts/reset-1", headers=headers) == (200, receipt)
    with pytest.raises(APIError, match="operation_id_reuse_mismatch"):
        service.request("POST", path, headers=headers,
                        body={**body, "input": {**fields, "password_hash": "$2y$12$" + "b" * 53}})
    assert calls == [True]
    assert delivered == [("/api/v1/agent/receipts/reset-1", receipt)]
    serialized = next((tmp_path / "receipts").glob("*.json")).read_text()
    assert password_hash not in serialized and "password_hash" not in serialized
    assert all(value not in serialized for value in (fields["email"], fields["first_name"], fields["last_name"]))


def test_registered_listener_does_not_hold_wal_between_requests(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing

    from mcd_agent.enrollment import EnrollmentResult

    auth_path = tmp_path / "mcd-api-auth.db"
    state_path = tmp_path / "mcd-state.db"
    with closing(APICredentialStore(auth_path)) as store:
        store.install_registration(
            EnrollmentResult(
                "registration", "fixture-host", "fixture-agent", 5,
                "https://fixture-agent.example/api/v1/agent", "enrolled",
                "https://mcc.example", "fixture-state", "fixture-catalog",
            ), "fixture-inbound",
        )
        assert store.authenticate(token="fixture-inbound", host_uid="fixture-host", capability="health")
        for suffix in ("-wal", "-shm"):
            assert not auth_path.with_name(auth_path.name + suffix).exists()

        with ThreadPoolExecutor(max_workers=4) as executor:
            sequences = list(executor.map(
                lambda _: registration_for_state(state_path, next_sequence=True)["sequence"], range(8)
            ))
        assert sorted(sequences) == list(range(1, 9))
        assert store.registration()["sequence"] == 8
        assert store.registration()["catalog_credential"] == "fixture-catalog"
        for suffix in ("-wal", "-shm"):
            assert not auth_path.with_name(auth_path.name + suffix).exists()


def test_enrollment_issues_scoped_bearer_once_and_identity_is_bound(tmp_path: Path) -> None:
    service = _service(tmp_path)
    service.credentials.stage_enrollment_token(
        token="enrollment-token-012345678901234567890",
        registration_id="registration-001",
        host_uid="mcd-agent-fixture-001",
        expires_at=4_000_000_000,
    )

    status, enrolled = service.request(
        "POST",
        "/api/v1/agent/enrollment",
        body={
            "schema": "mcd-agent-enrollment-request-v1",
            "registration_id": "registration-001",
            "host_uid": "mcd-agent-fixture-001",
            "nonce": "nonce-001",
            "bootstrap_token": "enrollment-token-012345678901234567890",
        },
    )
    assert status == 200
    assert enrolled["status"] == "enrolled"
    assert enrolled["identity"]["host_uid"] == "mcd-agent-fixture-001"
    assert enrolled["generation"] == 1
    assert enrolled["credential"]

    headers = {"Authorization": f"Bearer {enrolled['credential']}"}
    status, identity = service.request("GET", "/api/v1/agent/identity", headers=headers)
    assert status == 200
    assert identity["schema"] == "mcd-agent-identity-v1"
    assert identity["config_sha256"] == "a" * 64

    with pytest.raises(APIError, match="enrollment_token_invalid"):
        service.request(
            "POST",
            "/api/v1/agent/enrollment",
            body={
                "schema": "mcd-agent-enrollment-request-v1",
                "registration_id": "registration-001",
                "host_uid": "mcd-agent-fixture-001",
                "nonce": "nonce-002",
                "bootstrap_token": "enrollment-token-012345678901234567890",
            },
        )


def test_read_operation_is_typed_durable_and_idempotent(tmp_path: Path) -> None:
    service = _service(tmp_path)
    store = service.credentials
    store.stage_enrollment_token(
        token="enrollment-token-012345678901234567890",
        registration_id="registration-001",
        host_uid="mcd-agent-fixture-001",
        expires_at=4_000_000_000,
    )
    _status, enrolled = service.request(
        "POST",
        "/api/v1/agent/enrollment",
        body={
            "schema": "mcd-agent-enrollment-request-v1",
            "registration_id": "registration-001",
            "host_uid": "mcd-agent-fixture-001",
            "nonce": "nonce-001",
            "bootstrap_token": "enrollment-token-012345678901234567890",
        },
    )
    headers = {"Authorization": f"Bearer {enrolled['credential']}"}
    request = {
        "schema": "mcd-agent-operation-request-v1",
        "operation_id": "op-config-check-001",
        "run_id": "run-config-check-001",
        "idempotency_key": "idem-config-check-001",
        "operation": "config-check",
        "scope": {"host_uid": "mcd-agent-fixture-001"},
        "input": {},
    }
    status, first = service.request("POST", "/api/v1/agent/operations", headers=headers, body=request)
    assert status == 200
    assert first["status"] == "succeeded"
    assert first["result"]["config_sha256"] == "a" * 64

    status, second = service.request("POST", "/api/v1/agent/operations", headers=headers, body=request)
    assert status == 200
    assert second == first

    status, readback = service.request("GET", "/api/v1/agent/operations/op-config-check-001", headers=headers)
    assert status == 200
    assert readback == first

    altered = dict(request)
    altered["input"] = {"unexpected": True}
    with pytest.raises(APIError, match="operation_id_reuse_mismatch"):
        service.request("POST", "/api/v1/agent/operations", headers=headers, body=altered)


def test_api_rejects_missing_auth_and_host_binding(tmp_path: Path) -> None:
    service = _service(tmp_path)
    with pytest.raises(APIError, match="unauthorized"):
        service.request("GET", "/api/v1/agent/health")

    service.credentials.stage_enrollment_token(
        token="enrollment-token-012345678901234567890",
        registration_id="registration-001",
        host_uid="mcd-agent-fixture-001",
        expires_at=4_000_000_000,
    )
    _status, enrolled = service.request(
        "POST",
        "/api/v1/agent/enrollment",
        body={
            "schema": "mcd-agent-enrollment-request-v1",
            "registration_id": "registration-001",
            "host_uid": "mcd-agent-fixture-001",
            "nonce": "nonce-001",
            "bootstrap_token": "enrollment-token-012345678901234567890",
        },
    )
    with pytest.raises(APIError, match="host_binding_mismatch"):
        service.request(
            "POST",
            "/api/v1/agent/operations",
            headers={"Authorization": f"Bearer {enrolled['credential']}"},
            body={
                "schema": "mcd-agent-operation-request-v1",
                "operation_id": "op-other-host-001",
                "idempotency_key": "idem-other-host-001",
                "operation": "identity",
                "scope": {"host_uid": "other-host"},
                "input": {},
            },
        )


def test_loopback_https_boundary_routes_real_http_requests(tmp_path: Path) -> None:
    service = _service(tmp_path)
    service.credentials.stage_enrollment_token(
        token="enrollment-token-012345678901234567890",
        registration_id="registration-001",
        host_uid="mcd-agent-fixture-001",
        expires_at=4_000_000_000,
    )
    try:
        server = MCDAPIServer(("127.0.0.1", 0), service)
    except PermissionError:
        pytest.skip("sandbox does not permit loopback sockets")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}/api/v1/agent"
    try:
        with pytest.raises(error.HTTPError) as missing:
            request.urlopen(request.Request(base + "/health"), timeout=2)
        assert missing.value.code == 401

        payload = {
            "schema": "mcd-agent-enrollment-request-v1",
            "registration_id": "registration-001",
            "host_uid": "mcd-agent-fixture-001",
            "nonce": "nonce-001",
            "bootstrap_token": "enrollment-token-012345678901234567890",
        }
        enroll_request = request.Request(
            base + "/enrollment",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with request.urlopen(enroll_request, timeout=2) as response:
            enrolled = json.loads(response.read())
        health_request = request.Request(base + "/health", headers={"Authorization": f"Bearer {enrolled['credential']}"})
        with request.urlopen(health_request, timeout=2) as response:
            health = json.loads(response.read())
        assert health["status"] == "ok"
        assert health["identity"]["host_uid"] == "mcd-agent-fixture-001"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


class _EnrollmentResponse:
    def __init__(self, value: dict[str, object] | None = None, *, status: int = 200) -> None:
        self.status = status
        self._raw = json.dumps(value or {}).encode("utf-8")
        self.closed = False

    def read(self, _limit: int) -> bytes:
        return self._raw

    def close(self) -> None:
        self.closed = True


def test_mcc_enrollment_posts_exact_payload_and_validates_binding() -> None:
    registration_id = "00000000-0000-0000-0000-000000000001"
    seen: dict[str, object] = {}

    def opener(req, timeout):
        seen["url"] = req.full_url
        seen["timeout"] = timeout
        seen["authorization"] = req.get_header("Authorization")
        seen["body"] = json.loads(req.data.decode("utf-8"))
        return _EnrollmentResponse({
            "schema": "mcc-mcd-enrollment-response-v1",
            "registration_id": registration_id,
            "host_uid": "host-001",
            "agent_id": "agent-001",
            "generation": 4,
            "api_url": expected_api_url(registration_id),
            "status": "enrolled",
        })

    result = enroll_with_mcc(
        bootstrap_url="https://mcc.example" + expected_bootstrap_path(registration_id),
        bootstrap_proof="proof-001",
        registration_id=registration_id,
        host_uid="host-001",
        agent_id="agent-001",
        generation=4,
        credential="local-bearer-001",
        opener=opener,
    )
    assert result.api_url == expected_api_url(registration_id)
    assert seen["authorization"] == "Bearer proof-001"
    assert seen["body"] == {
        "schema": "mcc-mcd-enrollment-v1",
        "host_uid": "host-001",
        "agent_id": "agent-001",
        "generation": 4,
        "credential": "local-bearer-001",
    }


def test_mcc_enrollment_rejects_non_https_redirect_and_wrong_identity() -> None:
    registration_id = "00000000-0000-0000-0000-000000000001"
    with pytest.raises(EnrollmentError, match="bootstrap_url_invalid"):
        enroll_with_mcc(
            bootstrap_url="http://mcc.example" + expected_bootstrap_path(registration_id),
            bootstrap_proof="proof",
            registration_id=registration_id,
            host_uid="host",
            agent_id="agent",
            generation=1,
            credential="credential",
            opener=lambda *_args, **_kwargs: pytest.fail("must reject before network"),
        )

    def wrong_response(_req, timeout):
        return _EnrollmentResponse({
            "schema": "mcc-mcd-enrollment-response-v1",
            "registration_id": registration_id,
            "host_uid": "other-host",
            "agent_id": "agent",
            "generation": 1,
            "api_url": expected_api_url(registration_id),
            "status": "enrolled",
        })

    with pytest.raises(EnrollmentError, match="enrollment_identity_mismatch"):
        enroll_with_mcc(
            bootstrap_url="https://mcc.example" + expected_bootstrap_path(registration_id),
            bootstrap_proof="proof",
            registration_id=registration_id,
            host_uid="host",
            agent_id="agent",
            generation=1,
            credential="credential",
            opener=wrong_response,
        )

    with pytest.raises(EnrollmentError, match="redirect_rejected"):
        enroll_with_mcc(
            bootstrap_url="https://mcc.example" + expected_bootstrap_path(registration_id),
            bootstrap_proof="proof",
            registration_id=registration_id,
            host_uid="host",
            agent_id="agent",
            generation=1,
            credential="credential",
            opener=lambda _req, timeout: _EnrollmentResponse(status=302),
        )


def test_instances_list_is_synchronous_host_scoped_and_typed(tmp_path: Path) -> None:
    service = _service(tmp_path)
    service.credentials.stage_enrollment_token(
        token="enrollment-token-012345678901234567890",
        registration_id="registration-001",
        host_uid="mcd-agent-fixture-001",
        expires_at=4_000_000_000,
    )
    _status, enrolled = service.request(
        "POST",
        "/api/v1/agent/enrollment",
        body={
            "schema": "mcd-agent-enrollment-request-v1",
            "registration_id": "registration-001",
            "host_uid": "mcd-agent-fixture-001",
            "nonce": "nonce-001",
            "bootstrap_token": "enrollment-token-012345678901234567890",
        },
    )
    install = MauticInstall(
        instance_uid="instance-001",
        name="fixture",
        root="/var/www/fixture/public_html",
        console_path="/var/www/fixture/public_html/bin/console",
        primary_domain="fixture.example",
        mautic_major=7,
        source="inventory",
    )
    with patch("mcd_agent.inventory.InstanceInventory.list_instances", return_value=[install]):
        status, receipt = service.request(
            "POST",
            "/api/v1/agent/operations",
            headers={"Authorization": f"Bearer {enrolled['credential']}"},
            body={
                "schema": "mcd-agent-operation-request-v1",
                "operation_id": "op-instances-list-001",
                "run_id": "run-instances-list-001",
                "idempotency_key": "idem-instances-list-001",
                "operation": "instances-list",
                "scope": {"host_uid": "mcd-agent-fixture-001"},
                "input": {},
            },
        )
    assert status == 200
    assert receipt["status"] == "succeeded"
    result = receipt["result"]
    assert result["schema"] == "mcd-agent-instances-v1"
    assert result["status"] == "ok"
    assert result["instances"] == [install.safe_dict()]
    assert isinstance(result["observed_at"], str)


def test_non_loopback_listener_requires_tls(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="api_tls_required_for_non_loopback"):
        serve(_config(tmp_path), bind_host="0.0.0.0", port=0)


def test_project_bootstrap_binds_distinct_credentials_and_reconciles_receipt(tmp_path, monkeypatch):
    registration_id = "00000000-0000-0000-0000-000000000001"
    proof, state_token = "p" * 48, "s" * 48
    caller_tokens = []
    outgoing = []

    def enroll_mcc(req, timeout):
        body = json.loads(req.data)
        assert req.get_header("Authorization") == f"Bearer {proof}"
        caller_tokens.append(body["credential"])
        return _EnrollmentResponse({
            "schema": "mcc-mcd-enrollment-response-v1", "registration_id": registration_id,
            "host_uid": body["host_uid"], "agent_id": body["agent_id"], "generation": body["generation"],
            "project": "team-one", "mcdid": "000h0", "state_credential": state_token,
            "api_url": "https://team-one-000h0.mcd-mcc.link/api/v1/agent", "status": "enrolled",
        })

    def post_message(registration, path, body, *, timeout):
        assert registration["state_credential"] == state_token
        outgoing.append((path, body))
        # A first timeout leaves the durable receipt eligible for retry.
        return len(outgoing) > 1, "fixture"

    monkeypatch.setattr("mcd_agent.api.post_registration_message", post_message)
    cfg = _config(tmp_path)
    with_store = APICredentialStore(tmp_path / "mcd-api-auth.db")
    result = enroll_from_bootstrap(
        with_store, credentials_input=StringIO(proof + "\n"), api_hostname="team-one-000h0.mcd-mcc.link",
        bootstrap_url="https://mcc.example" + expected_bootstrap_path(registration_id),
        registration_id=registration_id, host_uid="host-001", agent_id="agent-001",
        generation=7, opener=enroll_mcc,
    )
    assert state_token not in repr(result)
    assert "state_credential" not in result.safe_dict()
    with_store.close()
    service = MCDAPIService(cfg)
    headers = {"Authorization": f"Bearer {caller_tokens[0]}"}
    _, identity = service.request("GET", "/api/v1/agent/identity", headers=headers)
    assert (identity["host_uid"], identity["agent_id"], identity["generation"]) == ("host-001", "agent-001", 7)
    with pytest.raises(APIError, match="unauthorized"):
        service.request("GET", "/api/v1/agent/identity", headers={"Authorization": f"Bearer {state_token}"})
    with pytest.raises(APIError, match="route_not_found"):
        service.request("POST", "/api/v1/agent/enrollment", body={})
    body = {
        "schema": "mcd-agent-operation-request-v1", "operation_id": "op-r", "run_id": "run-r",
        "idempotency_key": "idem-r", "scope": {"host_uid": "host-001"},
        "operation": "instances-list", "input": {},
    }
    _, receipt = service.request("POST", "/api/v1/agent/operations", headers=headers, body=body)
    assert receipt["status"] == "succeeded"
    with pytest.raises(APIError, match="operation_id_reuse_mismatch"):
        service.request("POST", "/api/v1/agent/operations", headers=headers, body={**body, "run_id": "other-run"})
    with pytest.raises(APIError, match="idempotency_key_already_claimed"):
        service.request("POST", "/api/v1/agent/operations", headers=headers, body={**body, "operation_id": "other-op"})
    assert registration_for_state(cfg.state_db_path, next_sequence=True)["sequence"] == 1
    reg = registration_for_state(cfg.state_db_path, next_sequence=True)
    assert reg["sequence"] == 2
    service.receipts.retry_pending(reg)
    service.receipts.retry_pending(reg)
    assert outgoing[0] == outgoing[1]
    assert len(outgoing) == 2
    assert outgoing[0][0] == "/api/v1/agent/receipts/op-r"
    assert service.request("GET", "/api/v1/agent/receipts/op-r", headers=headers)[1] == receipt
    service.credentials.close()


@pytest.mark.parametrize("hostname", ["wrong.example", "team-000I0.mcd-mcc.link", "team-00001.mcd-mcc.link:443"])
def test_project_bootstrap_rejects_invalid_hostname_before_network(hostname):
    with pytest.raises(EnrollmentError, match="enrollment_api_hostname_invalid"):
        enroll_from_bootstrap(None, credentials_input=StringIO(""), api_hostname=hostname)


def test_registration_acme_hook_uses_only_bound_mcc_challenge(monkeypatch, tmp_path):
    domain = "trial-00001.mcd-mcc.link"
    monkeypatch.setattr("mcd_agent.api.registration_for_state",
                        lambda _path: {"api_url": f"https://{domain}/api/v1/agent"})
    monkeypatch.setattr("mcd_agent.api.time.sleep", lambda _seconds: None)
    calls = []

    def post(_registration, path, body, **_kwargs):
        assert path == "/api/v1/agent/acme/registration-dns-01"
        assert body.keys() == {"operation", "validation"}
        operation = body["operation"]
        calls.append(operation)
        return True, "http_200", {
            "status": "ok", "record_name": f"_acme-challenge.{domain}",
            "provider_present": operation != "cleanup", "propagated": operation == "status",
        }

    monkeypatch.setattr("mcd_agent.api._post_registration", post)
    registration_acme_hook(tmp_path / "state.db", action="present", domain=domain, validation="v" * 43)
    registration_acme_hook(tmp_path / "state.db", action="cleanup", domain=domain, validation="v" * 43)
    with pytest.raises(APIError, match="acme_challenge_binding_invalid"):
        registration_acme_hook(tmp_path / "state.db", action="present", domain="elsewhere.test", validation="v" * 43)
    assert calls == ["present", "status", "cleanup"]


def test_typed_mautic_queue_has_one_durable_request_and_terminal_readback(monkeypatch, tmp_path):
    from collections import deque
    from contextlib import closing
    from mcd_agent.daemon import TaskStore, _dispatch_manual_requests_for_root
    from mcd_agent import api_mautic_queue

    service = _service(tmp_path)
    service.cfg.command_timeout_sec = 60
    console = tmp_path / "mautic" / "bin" / "console"
    console.parent.mkdir(parents=True)
    console.touch()
    install = MauticInstall(
        name="fixture", root=str(console.parent.parent), console_path=str(console),
        instance_uid="instance-0042", runtime_php_bin="/usr/bin/php", runtime_user="www-data",
        source="fixture",
    )
    monkeypatch.setattr(api_mautic_queue, "load_cached_install", lambda *_args, **_kwargs: install)
    monkeypatch.setattr(api_mautic_queue, "instance_maintenance_paused", lambda *_: False)
    token, generation = service.credentials.issue_credential(
        host_uid=service.identity["host_uid"], capabilities=["mautic-task"],
    )
    headers = {"Authorization": f"Bearer {token}"}
    request_body = {
        "schema": "mcd-agent-operation-request-v1", "operation": "mautic-task",
        "operation_id": "native-op", "run_id": "native-run", "idempotency_key": "native-key",
        "scope": {"host_uid": service.identity["host_uid"], "instance_uid": install.instance_uid},
        "input": {"task": "segments-update", "arguments": {"segment_id": 17}},
    }
    kwargs = {"body": request_body, "headers": headers}
    assert service.request("POST", "/api/v1/agent/operations", **kwargs)[0] == 202
    assert service.request("POST", "/api/v1/agent/operations", **kwargs)[1]["status"] == "queued"
    with closing(TaskStore(service.cfg.state_db_path, service.cfg)) as store:
        rows = store.pending_manual_requests(install.root)
        assert len(rows) == 1
        assert rows[0]["request_key"] == f"mcd-api:{generation}:native-op"
        assert rows[0]["request_instance_uid"] == install.instance_uid
        assert rows[0]["command_str"].split("\x1f")[-3:] == ["-i", "17", "--no-interaction"]
        # A cache task uses the normal dispatcher without requiring a segment DAG.
        cache_body = {**request_body, "operation_id": "cache-op", "idempotency_key": "cache-key",
                      "input": {"task": "cache-clear"}}
        assert service.request("POST", "/api/v1/agent/operations", body=cache_body, headers=headers)[0] == 202
        dispatched = []
        monkeypatch.setattr("mcd_agent.mautic_local_context.load_cached_install", lambda *_args, **_kwargs: install)
        monkeypatch.setattr("mcd_agent.daemon._submit_if_slot", lambda **kw: dispatched.append(kw) or True)
        # The segment item stays independent of this observed cache dispatch.
        original_pending = store.pending_manual_requests
        monkeypatch.setattr(store, "pending_manual_requests", lambda *a, **kw: [
            row for row in original_pending(*a, **kw) if row["task_type"] == "cache_clear"
        ])
        _dispatch_manual_requests_for_root(
            config=service.cfg, store=store, running={}, popens={}, root=install.root,
            seg_sql_ring=deque(), seg_prio_ring=deque(), seg_reg_ring=deque(),
            trg_prio_ring=deque(), trg_reg_ring=deque(), reb_prio_ring=deque(), reb_reg_ring=deque(),
        )
        assert len(dispatched) == 1
        assert dispatched[0]["args"][-2:] == ["cache:clear", "--no-interaction"]
        cache_status = "/api/v1/agent/receipts/cache-op"
        assert service.request("GET", cache_status, headers=headers)[1]["status"] == "running"
        store.finish_manual_request(dispatched[0]["manual_request_id"], "failed")
        assert service.request("GET", cache_status, headers=headers)[1]["error_code"] == "mautic_task_failed"
        store.mark_manual_request_launched(rows[0]["id"], "fixture")
        status_path = "/api/v1/agent/receipts/native-op"
        assert service.request("GET", status_path, headers=headers)[1]["status"] == "running"
        store.finish_manual_request(rows[0]["id"], "done")
    reopened = MCDAPIService(service.cfg, credentials=service.credentials, receipts=service.receipts)
    _, receipt = reopened.request("GET", status_path, headers=headers)
    assert receipt["status"] == "succeeded"
    assert receipt["result"] == {
        "queue_status": "done", "queue_request_id": rows[0]["id"], "task_type": "segment", "entity_id": 17,
    }
    assert reopened.request("POST", "/api/v1/agent/operations", **kwargs) == (200, receipt)


def test_registered_segment_waits_for_running_cycle_and_dispatches_same_request(monkeypatch, tmp_path):
    import subprocess
    import sys
    import time
    from collections import deque
    from contextlib import closing

    from mcd_agent import api_mautic_queue, daemon
    from mcd_agent.segment_admission import sync_cycle

    service = _service(tmp_path)
    service.cfg.command_timeout_sec = 60
    console = tmp_path / "mautic" / "bin" / "console"
    console.parent.mkdir(parents=True)
    console.touch()
    root = str(console.parent.parent)
    install = MauticInstall(
        name="fixture", root=root, console_path=str(console),
        instance_uid="instance-0042", runtime_php_bin="/usr/bin/php", runtime_user="www-data",
        source="fixture",
    )
    monkeypatch.setattr(api_mautic_queue, "load_cached_install", lambda *_args, **_kwargs: install)
    monkeypatch.setattr(api_mautic_queue, "instance_maintenance_paused", lambda *_: False)
    monkeypatch.setattr("mcd_agent.mautic_local_context.load_cached_install", lambda *_args, **_kwargs: install)

    token, generation = service.credentials.issue_credential(
        host_uid=service.identity["host_uid"], capabilities=["mautic-task"],
    )
    headers = {"Authorization": f"Bearer {token}"}
    operations = "/api/v1/agent/operations"
    segment_receipt = "/api/v1/agent/receipts/segment-125"
    request_body = {
        "schema": "mcd-agent-operation-request-v1", "operation": "mautic-task",
        "operation_id": "segment-125", "run_id": "native-run", "idempotency_key": "segment-key",
        "scope": {"host_uid": service.identity["host_uid"], "instance_uid": install.instance_uid},
        "input": {"task": "segments-update", "arguments": {"segment_id": 125}},
    }
    cache_body = {
        **request_body, "operation_id": "cache-op", "idempotency_key": "cache-key",
        "input": {"task": "cache-clear"},
    }

    assert service.request("POST", operations, body=request_body, headers=headers)[0] == 202
    assert service.request("POST", operations, body=cache_body, headers=headers)[0] == 202

    spawned = []

    def spawn(_config, *, args, **_kwargs):
        spawned.append(args)
        return subprocess.Popen([sys.executable, "-c", "pass"])

    monkeypatch.setattr(daemon, "_spawn_scheduler_task", spawn)
    monkeypatch.setattr(daemon, "_SEGMENT_DISPATCH_WAKEUP", None)

    with closing(daemon.TaskStore(service.cfg.state_db_path, service.cfg)) as store:
        first_id = store.pending_manual_requests(root)[0]["id"]
        cycle_key = daemon._segment_cycle_key(root)
        state, _, _ = sync_cycle(
            None, planned_ids=[125], never_built=[125], running_ids=[125], now_ts=time.time(),
        )
        store.put_runtime_sync(cycle_key, state)
        automatic = daemon.RunningTask(
            row_id=0, root=root, task_key=daemon._task_key(root, "segment", 125),
            task_type="segment", entity_id=125, command_str="fixture",
            timeout_sec=60, attempts=1, started_at=time.time(), pid=42,
        )
        automatic.row_id = store.add_running(automatic)
        running = {automatic.task_key: automatic}
        popens = {}

        def dispatch():
            daemon._dispatch_manual_requests_for_root(
                config=service.cfg, store=store, running=running, popens=popens,
                root=root, mautic_major=7,
                seg_sql_ring=deque(), seg_prio_ring=deque(), seg_reg_ring=deque(),
                trg_prio_ring=deque(), trg_reg_ring=deque(), reb_prio_ring=deque(), reb_reg_ring=deque(),
            )

        try:
            dispatch()
            dispatch()
            assert [args[-2:] for args in spawned] == [["cache:clear", "--no-interaction"]]
            _, queued = service.request("GET", segment_receipt, headers=headers)
            assert queued["status"] == "queued"
            assert queued["operation_id"] == "segment-125"
            assert queued["instance_uid"] == install.instance_uid
            assert queued["result"] == {
                "queue_status": "pending", "queue_request_id": first_id, "task_type": "segment", "entity_id": 125,
            }
            assert "started_at" not in queued
            row, = store.pending_manual_requests(root)
            assert row["id"] == first_id
            assert row["request_key"] == f"mcd-api:{generation}:segment-125"
            assert row["launched_at"] is None

            cache_key = daemon._task_key(root, "cache_clear", None)
            assert popens[cache_key].wait(timeout=10) == 0
            cache_task = running.pop(cache_key)
            store.finish(cache_task.row_id, "done", 0, None)
            store.finish_manual_request(cache_task.manual_request_id, "done")
            store.finish(automatic.row_id, "done", 0, None)
            del running[automatic.task_key]
            daemon._segment_cycle_terminal(
                store, root=root, entity_id=125, success=True, note=None, now_ts=time.time(),
            )
            assert store.get_runtime_sync(cycle_key)["done"] == [125]

            dispatch()
            dispatch()
            assert len(spawned) == 2
            assert spawned[1][-4:] == ["mautic:segments:update", "-i", "125", "--no-interaction"]
            manual = running[automatic.task_key]
            assert manual.manual_request_id == first_id
            _, started = service.request("GET", segment_receipt, headers=headers)
            assert started["status"] == "running"
            assert started["operation_id"] == queued["operation_id"]
            assert started["instance_uid"] == queued["instance_uid"]
            assert started["result"] == {**queued["result"], "queue_status": "launched"}
            assert started["started_at"] >= started["accepted_at"]
            assert service.request("POST", operations, body=request_body, headers=headers) == (202, started)
            assert not store.pending_manual_requests(root)

            assert popens[automatic.task_key].wait(timeout=10) == 0
            store.finish(manual.row_id, "done", 0, None)
            store.finish_manual_request(first_id, "done")
            daemon._segment_cycle_manual_terminal(
                store, root=root, request_id=first_id, success=True, note=None, now_ts=time.time(),
            )
            _, completed = service.request("GET", segment_receipt, headers=headers)
            assert completed["status"] == "succeeded"
            assert completed["started_at"] == started["started_at"]
            assert completed["result"] == {**queued["result"], "queue_status": "done"}
            assert store.get_runtime_sync(cycle_key)["done"] == [125]
        finally:
            for process in popens.values():
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=10)


@pytest.mark.parametrize(
    ("task", "command", "arguments", "entity"),
    [
        ("segments-update", "mautic:segments:update", {}, None),
        ("segments-update", "mautic:segments:update", None, None),
        ("segments-update", "mautic:segments:update", {"segment_id": 17}, 17),
        ("campaigns-update", "mautic:campaigns:rebuild", {}, None),
        ("campaigns-rebuild", "mautic:campaigns:rebuild", {}, None),
        ("campaigns-rebuild", "mautic:campaigns:rebuild", None, None),
        ("campaigns-rebuild", "mautic:campaigns:rebuild", {"campaign_id": 19}, 19),
        ("campaign-trigger", "mautic:campaigns:trigger", {}, None),
        ("campaign-trigger", "mautic:campaigns:trigger", None, None),
        ("campaign-trigger", "mautic:campaigns:trigger", {"campaign_id": 23}, 23),
        ("import", "mautic:import", {}, None),
        ("import", "mautic:import", {"import_id": 41}, 41),
        ("cache-hard", "cache-hard", {}, None),
        ("permissions-repair", "permissions-repair", {}, None),
    ],
)
def test_typed_mautic_task_variants_use_the_existing_queue(monkeypatch, tmp_path, task, command, arguments, entity):
    from contextlib import closing
    import sys

    from mcd_agent import api_mautic_queue
    from mcd_agent.enrollment import EnrollmentResult
    from mcd_scheduler_core.store import SQLiteTaskStore

    service = MCDAPIService(_config(tmp_path))
    service.cfg.command_timeout_sec = 60
    config = tmp_path / "mcd.toml"
    config.touch()
    service.cfg.config_file_path = str(config)
    console = tmp_path / "mautic/bin/console"
    console.parent.mkdir(parents=True)
    console.touch()
    install = MauticInstall(
        name="fixture", root=str(console.parent.parent), console_path=str(console),
        instance_uid="instance-0042", runtime_php_bin="/usr/bin/php", runtime_user="www-data",
        source="fixture",
    )
    monkeypatch.setattr(api_mautic_queue, "load_cached_install", lambda *a, **kw: install)
    monkeypatch.setattr(api_mautic_queue, "instance_maintenance_paused", lambda *a: False)
    generation = 11
    service.credentials.install_registration(
        EnrollmentResult(
            "fixture-registration", "fixture-host", "fixture-agent", generation,
            "https://fixture-agent.example/api/v1/agent", "enrolled", "https://mcc.example", "fixture-state",
        ), "fixture-inbound",
    )
    headers = {"Authorization": "Bearer fixture-inbound"}
    _, capabilities = service.request("GET", "/api/v1/agent/capabilities", headers=headers)
    advertised = next(item for item in capabilities["operations"] if item["operation"] == "mautic-task")
    assert task in advertised["tasks"]
    assert capabilities["api_capabilities"] == {
        "schema": "mcd-agent-operation-capabilities-v1",
        "mautic_tasks": advertised["tasks"],
        "run_all_tasks": advertised["run_all_tasks"],
        "plugin_operations": ["plugin-status"],
    }
    body = {
        "schema": "mcd-agent-operation-request-v1", "operation": "mautic-task",
        "operation_id": "variant-op", "idempotency_key": "variant-key",
        "scope": {"host_uid": service.identity["host_uid"], "instance_uid": install.instance_uid},
        "input": {"task": task, **({"arguments": arguments} if arguments is not None else {})},
    }
    assert service.request("POST", "/api/v1/agent/operations", body=body, headers=headers)[0] == 202
    assert service.request("POST", "/api/v1/agent/operations", body=body, headers=headers)[1]["status"] == "queued"
    with closing(SQLiteTaskStore(service.cfg.state_db_path)) as store:
        row, = store.pending_manual_requests(install.root)
        assert row["entity_id"] == entity
        assert row["request_key"] == f"mcd-api:{generation}:variant-op"
        assert row["request_instance_uid"] == install.instance_uid
        argv = row["command_str"].split("\x1f")
        if task in {"cache-hard", "permissions-repair"}:
            assert argv == [
                sys.executable, "-I", "-m", "mcd_mautic_queue_provider.filesystem",
                command, str(config), install.root, install.instance_uid,
            ]
        elif entity is None:
            assert argv[-2:] == [command, "--no-interaction"]
            assert not {"-i", "--id", "--segment-id", "--campaign-id"}.intersection(argv)
        else:
            assert argv[-4:] == [command, "-i", str(entity), "--no-interaction"]
        store.mark_manual_request_launched(row["id"], "fixture")
        store.finish_manual_request(row["id"], "done")
    _, receipt = service.request("GET", "/api/v1/agent/receipts/variant-op", headers=headers)
    assert receipt["status"] == "succeeded"

    invalid = {**body, "operation_id": "invalid-op", "idempotency_key": "invalid-key",
               "input": {"task": task, "arguments": {"argv": ["sh"]}}}
    assert service.request("POST", "/api/v1/agent/operations", body=invalid, headers=headers)[0] == 422


@pytest.mark.parametrize(
    ("operation", "handler", "relative"),
    [
        ("cache-hard", "_run_cache_hard_clear", "var/cache"),
        ("permissions-repair", "_run_permissions_fix", "var/cache"),
    ],
)
def test_queued_filesystem_operation_rebinds_before_mutation(monkeypatch, tmp_path, operation, handler, relative):
    from types import SimpleNamespace

    from mcd_mautic_queue_provider import filesystem

    root = tmp_path / "mautic"
    target = root / relative
    target.parent.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    cfg = SimpleNamespace(
        fs_permissions_guard_paths=[relative], fs_permissions_guard_fix_console_exec=False,
        mautic_run_as_user="default-user",
    )
    install = SimpleNamespace(root=str(root), runtime="host", runtime_user="instance-user")
    monkeypatch.setattr(filesystem, "load_config", lambda *a, **kw: cfg)
    monkeypatch.setattr(filesystem, "load_cached_install", lambda *a, **kw: install)
    monkeypatch.setattr(filesystem, "instance_maintenance_paused", lambda *a: False)
    calls = []

    def run(cfg, root, *, run_as_user):
        calls.append((root, run_as_user))
        return 0, "ok"

    monkeypatch.setattr(f"mcd_agent.cli.{handler}", run)
    command = [operation, str(tmp_path / "mcd.toml"), str(root), "bound-instance"]
    target.symlink_to(outside, target_is_directory=True)
    assert filesystem.main(command) == 2
    assert calls == []
    target.unlink()
    target.mkdir()
    assert filesystem.main(command) == 0
    assert calls == [(str(root), "instance-user")]


def test_optional_external_plugin_capabilities_and_authenticated_dispatch(monkeypatch, tmp_path):
    service = _service(tmp_path)
    token, _ = service.credentials.issue_credential(
        host_uid=service.identity["host_uid"], capabilities=["capabilities", "external-plugin"],
    )
    headers = {"Authorization": f"Bearer {token}"}
    route = "/api/v1/agent/capabilities"
    assert "external_plugins" not in service.request("GET", route, headers=headers)[1]

    projection = {"capabilities": [{"identity": "wazuh-component", "operations": [{"id": "status"}],
                                    "descriptor": {"descriptor_schema": "mcd-external-plugin-v1"}}]}
    calls = []

    def installed(_cfg, **kwargs):
        calls.append(kwargs)
        return 0, '{"status":"ok"}'

    monkeypatch.setattr("mcd_agent.api.external_component_capability_projection", lambda *_a, **_k: projection)
    monkeypatch.setattr("mcd_agent.api.run_external_component_operation", installed)
    assert service.request("GET", route, headers=headers)[1]["external_plugins"] == [
        {"identity": "wazuh-component", "operations": [{"id": "status"}]},
    ]
    body = {
        "schema": "mcd-agent-operation-request-v1", "operation": "external-plugin",
        "operation_id": "wazuh-status", "idempotency_key": "wazuh-status",
        "input": {"identity": "wazuh-component", "action": "status"},
    }
    with pytest.raises(APIError, match="unauthorized"):
        service.request("POST", "/api/v1/agent/operations", body=body)
    status, receipt = service.request("POST", "/api/v1/agent/operations", headers=headers, body=body)
    assert status == 200 and receipt["result"] == {"status": "ok"}
    assert service.request("POST", "/api/v1/agent/operations", headers=headers, body=body) == (status, receipt)
    assert calls == [{"identity": "wazuh-component", "operation": "status", "operation_input": {}, "installed_only": True}]


def test_instance_monitor_stream_sends_empty_and_changed_frames_without_new_requests(tmp_path, monkeypatch):
    from http.client import HTTPConnection
    import os
    import sqlite3
    import time

    from mcd_agent import signals
    from mcd_agent.api import MONITORING_PATH
    from mcd_agent.enrollment import EnrollmentResult
    from mcd_agent.inventory import InstanceInventory

    service = _service(tmp_path)
    service.credentials.install_registration(EnrollmentResult(
        "registration", "fixture-host", "fixture-agent", 5, "https://fixture-agent.example/api/v1/agent",
        "enrolled", "https://mcc.example", "fixture-state", "fixture-catalog",
    ), "fixture-inbound")
    root = "/srv/selected"
    with InstanceInventory(service.cfg.state_db_path) as inventory:
        with inventory.conn:
            inventory._upsert_install(MauticInstall(name="Fixture", root=root, source="fixture",
                console_path=f"{root}/bin/console", instance_uid="selected.example"))
    with sqlite3.connect(service.cfg.state_db_path) as db:
        db.executescript("""
            CREATE TABLE tasks (id INTEGER, root TEXT, task_key TEXT, task_type TEXT,
                entity_id INTEGER, pid INTEGER, command_str TEXT, started_at REAL,
                finished_at REAL, state TEXT, rc INTEGER);
            CREATE TABLE runtime_sync (key TEXT, payload_json TEXT, updated_at REAL);
        """)
    monkeypatch.setattr(signals, "_ps_console_processes", lambda: [
        {"pid": 2, "elapsed_sec": 1, "args": "php /srv/other/bin/console mautic:segments:update -i 55"},
    ])
    server = MCDAPIServer(("127.0.0.1", 0), service)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    connection = HTTPConnection("127.0.0.1", server.server_port, timeout=6)
    path = MONITORING_PATH + "?instance_uid=selected.example"
    try:
        connection.request("GET", path)
        with connection.getresponse() as rejected:
            assert rejected.status == 401
        connection.request("GET", path, headers={"Authorization": "Bearer fixture-inbound"})
        with connection.getresponse() as response:
            assert response.headers.get_content_type() == "text/event-stream"
            assert response.getheader("X-Accel-Buffering") == "no"

            def next_frame():
                line = response.readline()
                assert response.readline() == b"\n"
                return json.loads(line[6:]) if line.startswith(b"data: ") else None

            initial = next_frame()
            assert initial["generation"] == 5
            assert initial["signals"]["details"]["scheduler"]["sample"] == []
            assert initial["signals"]["details"]["php_console_recent"] == []
            now = time.time()
            with sqlite3.connect(service.cfg.state_db_path) as db:
                db.executemany("INSERT INTO tasks VALUES (?, ?, ?, 'segment', ?, ?, '', ?, NULL, 'running', NULL)",
                               [(1, root, 'a', 13, os.getpid(), now), (2, '/srv/other', 'b', 55, os.getpid(), now)])
            update = next_frame()
            assert [item["entity_id"] for item in update["signals"]["details"]["scheduler"]["sample"]] == [13]
            assert next_frame() is None
        assert not list((tmp_path / "receipts").glob("*.json"))
    finally:
        connection.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
