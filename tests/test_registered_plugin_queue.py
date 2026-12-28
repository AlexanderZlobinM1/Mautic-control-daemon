from contextlib import closing
import hashlib
import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from mcd_agent import api_plugin_queue, plugin_jobs
from mcd_agent.api import APIError, MCDAPIService
from mcd_agent.enrollment import EnrollmentResult
from mcd_agent.models import MauticInstall
from mcd_scheduler_core.store import SQLiteTaskStore
from test_mcd_api import _config


def _publication(data=b"published bytes"):
    row = {
        "plugin_uid": "fixture:7.2", "package_uid": "fixture-stable:7.2",
        "package": "fixture-2.0.0.zip", "version": "2.0.0", "bundle": "FixtureBundle",
        "size_bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(), "enabled": True,
    }
    manifest = {"manifest_version": 1, "mautic_major": 7, "plugins": [row]}
    digest = hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    inputs = {
        "plugin_uid": row["plugin_uid"], "package_uid": row["package_uid"], "manifest_sha256": digest,
        "plugin_package": row["package"], "target_version": row["version"],
    }
    return manifest, inputs, [{"id": row["package_uid"], "sha256": row["sha256"], "size": len(data)}]


def test_registered_catalog_verifies_manifest_and_archive_on_one_origin(monkeypatch, tmp_path):
    registration = {
        "host_uid": "host", "agent_id": "agent", "generation": 8, "catalog_credential": "fixture-catalog",
        "mcc_origin": "https://mcc.example",
    }
    data = b"published bytes"
    manifest, inputs, pins = _publication(data)
    calls = []

    def open_request(req, *, timeout):
        assert req.get_header("Authorization") == "Bearer fixture-catalog"
        assert req.full_url.startswith("https://mcc.example/api/v1/agent/catalog/plugins")
        calls.append(req)
        if req.get_method() == "POST":
            assert json.loads(req.data) == {
                "schema": "mcd-plugin-catalog-request-v1", "host_uid": "host", "agent_id": "agent",
                "generation": 8, "mautic_major": 7, "manifest_sha256": inputs["manifest_sha256"],
            }
            return io.BytesIO(json.dumps(manifest).encode())
        assert req.full_url.endswith(f'/artifacts/{pins[0]["sha256"]}/fixture-stable%3A7.2')
        return io.BytesIO(data)

    monkeypatch.setattr(api_plugin_queue, "request", SimpleNamespace(
        build_opener=lambda policy: SimpleNamespace(open=open_request),
    ))
    install = SimpleNamespace(mautic_major=7)
    publication = api_plugin_queue._read_publication(registration, None, install, inputs, pins, tmp_path)
    assert publication.archive_path.read_bytes() == data
    assert [req.get_method() for req in calls] == ["POST", "GET"]

    calls.clear()
    assert api_plugin_queue._read_publication(registration, None, install, inputs, pins, tmp_path) == publication
    assert calls == []
    publication.archive_path.write_bytes(b"corrupt")
    assert api_plugin_queue._read_publication(registration, None, install, inputs, pins, tmp_path) == publication
    assert publication.archive_path.read_bytes() == data
    assert [req.get_method() for req in calls] == ["GET"]

    calls.clear()
    (tmp_path / f"{inputs['manifest_sha256']}.json").unlink()
    manifest["plugins"][0]["version"] = "2.0.1"
    with pytest.raises(ValueError, match="plugin_catalog_manifest_mismatch"):
        api_plugin_queue._read_publication(registration, None, install, inputs, pins, tmp_path)
    assert [req.get_method() for req in calls] == ["POST"]


def test_prepared_archive_reaches_native_applier_without_redownloading(monkeypatch, tmp_path):
    from mcd_agent import plugins

    data = b"prepared-plugin"
    archive = tmp_path / "plugin.zip"
    archive.write_bytes(data)
    plugin_dir = tmp_path / "plugins"
    plugin_dir.mkdir()
    calls = []

    def apply(cfg, *, operation, runtime):
        assert operation == "plugin_filesystem_apply"
        assert Path(runtime["archive_path"]).read_bytes() == data
        calls.append(operation)
        return {"status": "applied"}

    monkeypatch.setattr(plugins, "_resolve_plugins_dir", lambda *a, **kw: plugin_dir)
    monkeypatch.setattr(plugins, "_configured_plugin_filesystem_operation", apply)
    monkeypatch.setattr(plugins, "_fetch_file", lambda *a, **kw: pytest.fail("unnecessary archive download"))
    cfg = SimpleNamespace()
    kwargs = {
        "config": cfg, "root": str(tmp_path), "bundle": "FixtureBundle",
        "package_url": "https://mcc.example/digest-pinned-package", "token": None, "fallback_ip": None,
        "state_filename": ".mcd-plugin.json", "state_payload": {"sha256": hashlib.sha256(data).hexdigest()},
        "prepared_archive": archive,
    }
    plugins._install_or_replace_plugin(**kwargs)
    assert calls == ["plugin_filesystem_apply"]
    archive.write_bytes(b"changed")
    with pytest.raises(RuntimeError, match="plugin_archive_digest_mismatch"):
        plugins._install_or_replace_plugin(**kwargs)
    assert calls == ["plugin_filesystem_apply"]


def test_registered_plugin_mutation_replays_same_queue_and_reads_native_receipt(monkeypatch, tmp_path):
    cfg = _config(tmp_path)
    Path(cfg.config_file_path).touch()
    cfg.command_timeout_sec = 60
    root = tmp_path / "mautic"
    root.mkdir()
    install = MauticInstall(
        name="fixture", root=str(root), console_path=str(root / "bin/console"),
        instance_uid="instance-0042", source="fixture",
    )
    service = MCDAPIService(cfg)
    service.credentials.install_registration(
        EnrollmentResult(
            "registration", "fixture-host", "fixture-agent", 5,
            "https://fixture-agent.example/api/v1/agent", "enrolled",
            "https://mcc.example", "fixture-state", "fixture-catalog",
        ), "fixture-inbound",
    )
    headers = {"Authorization": "Bearer fixture-inbound"}
    monkeypatch.setattr(api_plugin_queue, "load_cached_install", lambda *a, **kw: install)
    monkeypatch.setattr(api_plugin_queue, "instance_maintenance_paused", lambda *a: False)
    monkeypatch.setattr("mcd_agent.plugins.plugin_filesystem_component_preflight",
                        lambda *a, **kw: {"status": "ready"})
    monkeypatch.setattr("mcd_agent.api.external_component_capability_projection", lambda *a, **kw: {
        "capabilities": [], "components": [{"identity": "plugin-filesystem-component", "status": "ready"}],
    })
    _, capabilities = service.request("GET", "/api/v1/agent/capabilities", headers=headers)
    assert capabilities["api_capabilities"]["plugin_operations"] == [
        "plugin-install", "plugin-reinstall", "plugin-remove", "plugin-status", "plugin-update",
    ]
    _, inputs, pins = _publication()
    body = {
        "schema": "mcd-agent-operation-request-v1", "operation": "plugin-install",
        "operation_id": "plugin-op", "idempotency_key": "plugin-key",
        "scope": {"host_uid": "fixture-host", "instance_uid": install.instance_uid},
        "input": inputs, "artifact_pins": pins,
    }
    assert service.request("POST", "/api/v1/agent/operations", body=body, headers=headers)[0] == 202
    assert service.request("POST", "/api/v1/agent/operations", body=body, headers=headers)[1]["status"] == "queued"
    with closing(SQLiteTaskStore(cfg.state_db_path)) as store:
        row, = store.pending_manual_requests(str(root))
        assert row["task_type"] == "plugins_apply"
        assert row["request_instance_uid"] == install.instance_uid
        assert row["request_key"] == "mcd-api:5:plugin-op"
        assert "fixture-catalog" not in row["command_str"]
        store.mark_manual_request_launched(row["id"], "fixture")
        store.finish_manual_request(row["id"], "done")
    native = plugin_jobs.with_receipt({
        "schema": "mcd-plugin-operation-result-v2", "operation_id": "plugin-op",
        "instance_uid": install.instance_uid, "action": "install", "terminal": True,
        "status": "success", "rc": 0,
    })
    output = Path(plugin_jobs.output_paths(cfg.state_db_path, "plugin-op")[0])
    output.parent.mkdir()
    output.write_text("MCD_PLUGIN_OPERATION_RESULT=" + json.dumps(native))
    _, receipt = service.request("GET", "/api/v1/agent/receipts/plugin-op", headers=headers)
    assert receipt["status"] == "succeeded"
    assert receipt["result"]["plugin_receipt"] == native

    token, _ = service.credentials.issue_credential(host_uid="fixture-host", capabilities=["mautic-task"])
    with pytest.raises(APIError, match="unauthorized"):
        service.request("POST", "/api/v1/agent/operations", body=body,
                        headers={"Authorization": f"Bearer {token}"})


def test_explicit_plugin_grant_preserves_existing_registration_and_rejects_limited_credentials(monkeypatch, tmp_path):
    from mcd_agent import api

    service = MCDAPIService(_config(tmp_path))
    result = EnrollmentResult(
        "registration", "fixture-host", "fixture-agent", 5,
        "https://fixture-agent.example/api/v1/agent", "enrolled",
        "https://mcc.example", "fixture-state", "fixture-catalog",
    )
    with monkeypatch.context() as fixture:
        fixture.setattr(api, "_SUPPORTED_OPERATIONS", api._BASE_OPERATIONS)
        service.credentials.install_registration(result, "fixture-inbound")
    binding = service.credentials.registration(next_sequence=True)
    body = {"schema": "mcd-agent-plugin-access-request-v1", "host_uid": result.host_uid,
            "agent_id": result.agent_id, "generation": result.generation}
    path = "/api/v1/agent/plugin-access"
    headers = {"Authorization": "Bearer fixture-inbound"}

    with pytest.raises(APIError, match="registration_generation_mismatch"):
        service.request("POST", path, headers=headers, body={**body, "agent_id": "wrong-agent"})
    before = service.credentials.authenticate(token="fixture-inbound", host_uid=result.host_uid)
    assert set(before["capabilities"]) == api._BASE_OPERATIONS
    status, receipt = service.request("POST", path, headers=headers, body=body)
    assert status == 200
    assert receipt == {**body, "schema": "mcd-agent-plugin-access-v1", "status": "enabled",
                       "operations": sorted(api_plugin_queue.OPERATIONS),
                       "catalog_credential_sha256": hashlib.sha256(b"fixture-catalog").hexdigest()}
    assert service.request("POST", path, headers=headers, body=body) == (200, receipt)
    assert service.credentials.registration() == binding
    after = service.credentials.authenticate(token="fixture-inbound", host_uid=result.host_uid)
    assert set(after["capabilities"]) == api._BASE_OPERATIONS | api_plugin_queue.OPERATIONS
    limited, new_generation = service.credentials.issue_credential(
        host_uid=result.host_uid, capabilities=["capabilities"],
    )
    with pytest.raises(APIError, match="plugin_access_requires_registered_controller"):
        service.request("POST", path, headers={"Authorization": f"Bearer {limited}"},
                        body={**body, "generation": new_generation})


def test_existing_registration_can_accept_first_catalog_credential_without_rotation(monkeypatch, tmp_path):
    from mcd_agent import api

    service = MCDAPIService(_config(tmp_path))
    state_token, inbound_token, first_catalog_token = "s" * 64, "i" * 64, "c" * 64
    with monkeypatch.context() as fixture:
        fixture.setattr(api, "_SUPPORTED_OPERATIONS", api._BASE_OPERATIONS)
        service.credentials.install_registration(EnrollmentResult(
            "registration", "fixture-host", "fixture-agent", 5,
            "https://fixture-agent.example/api/v1/agent", "enrolled", "https://mcc.example", state_token,
        ), inbound_token)
    binding = service.credentials.registration(next_sequence=True)
    body = {"schema": "mcd-agent-plugin-access-request-v1", "host_uid": "fixture-host",
            "agent_id": "fixture-agent", "generation": 5}
    headers, path = {"Authorization": f"Bearer {inbound_token}"}, "/api/v1/agent/plugin-access"
    with pytest.raises(APIError, match="plugin_catalog_registration_unavailable"):
        service.request("POST", path, headers=headers, body=body)
    for token in (state_token, inbound_token):
        with pytest.raises(APIError, match="plugin_catalog_credential_not_distinct"):
            service.request("POST", path, headers=headers, body={**body, "catalog_credential": token})
    assert service.credentials.registration() == binding
    resp = service.request("POST", path, headers=headers, body={**body, "catalog_credential": first_catalog_token})
    assert resp[0] == 200 and resp[1]["catalog_credential_sha256"] == hashlib.sha256(first_catalog_token.encode()).hexdigest()
    assert first_catalog_token not in json.dumps(resp)
    assert service.request("POST", path, headers=headers, body={**body, "catalog_credential": "d" * 64}) == resp
    assert service.request("POST", path, headers=headers, body=body) == resp
    assert service.credentials.registration() == {**binding, "catalog_credential": first_catalog_token}


def test_durable_plugin_mutations_do_not_replay_even_with_unlimited_scheduler_retries():
    from mcd_mautic_queue_provider.ranking import _effective_task_retry_max

    config = SimpleNamespace(task_retry_max=0)
    task = SimpleNamespace(task_type="plugins_apply", manual_request_id=25)
    assert _effective_task_retry_max(config, task) == 1
