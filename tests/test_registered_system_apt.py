from contextlib import closing
import json
from pathlib import Path
from subprocess import CompletedProcess
from types import SimpleNamespace

import pytest

from mcd_agent import apt_jobs, daemon, state_push, system_apt
from mcd_agent.api import APIError, MCDAPIService
from mcd_agent.enrollment import EnrollmentResult
from mcd_mautic_queue_provider.state import HybridTaskStore
from test_mcd_api import _config


@pytest.mark.parametrize("operation", ["apt-update", "apt-dist-upgrade"])
def test_registered_apt_uses_existing_host_queue(monkeypatch, tmp_path, operation):
    cfg = _config(tmp_path)
    cfg.command_timeout_sec = 10
    service = MCDAPIService(cfg)
    service.credentials.install_registration(EnrollmentResult(
        "registration", "fixture-host", "fixture-agent", 5,
        "https://fixture-agent.example/api/v1/agent", "enrolled",
        "https://mcc.example", "fixture-state", "fixture-catalog",
    ), "fixture-inbound")
    with service.credentials._connection(write=True) as conn:
        conn.execute("UPDATE api_credentials SET capabilities_json=?", (json.dumps(["capabilities"]),))
    monkeypatch.setattr(system_apt, "available", bool)
    headers = {"Authorization": "Bearer fixture-inbound"}
    body = {
        "schema": "mcd-agent-operation-request-v1", "operation": operation,
        "operation_id": "apt-fixture-op", "run_id": "mcc-run", "idempotency_key": "apt-fixture-key",
        "scope": {"host_uid": "fixture-host"}, "input": {}, "artifact_pins": [],
    }
    _, caps = service.request("GET", "/api/v1/agent/capabilities", headers=headers)
    assert caps["api_capabilities"]["host_operations"] == list(system_apt.OPERATIONS)
    with pytest.raises(APIError, match="host_binding_mismatch"):
        service.operation({**body, "scope": {"host_uid": "another-host"}}, headers)
    with pytest.raises(APIError, match="operation_schema_invalid"):
        service.operation({**body, "scope": {"host_uid": "fixture-host", "instance_uid": "instance"}}, headers)
    for _ in range(2):
        status, receipt = service.operation(body, headers)
        assert status == 202 and receipt["status"] == "queued" and receipt["run_id"] == "mcc-run"

    launched = []
    monkeypatch.setattr(daemon, "_submit_if_slot", lambda **kwargs: launched.append(kwargs) or True)
    with closing(HybridTaskStore(cfg.state_db_path, cfg)) as store:
        root = apt_jobs.host_task_root(cfg.state_db_path)
        row, = store.pending_manual_requests(root)
        busy = SimpleNamespace(root=root, manual_request_id=900)
        daemon._dispatch_host_manual_requests(config=cfg, store=store, running={"other-apt": busy}, popens={})
        assert not launched
        daemon._dispatch_host_manual_requests(config=cfg, store=store, running={}, popens={})
        assert launched[0]["manual_request_id"] == row["id"]
        assert launched[0]["task_type"] == system_apt.OPERATIONS[operation]
        assert launched[0]["args"] == system_apt.command(cfg, operation, "apt-fixture-op", 5)
        assert store.get_manual_request_status(row["id"]) == "launched"
        outcome = {"status": "ok", "update_rc": 0}
        if operation == "apt-dist-upgrade":
            outcome["upgrade_rc"] = 0
        Path(launched[0]["stdout_path"]).write_text(
            apt_jobs.TERMINAL_PREFIX + json.dumps(apt_jobs.terminal_result("apt-fixture-op", outcome)),
        )
        store.finish_manual_request(row["id"], "done")

    reopened = MCDAPIService(cfg)
    _, terminal = reopened.request("GET", "/api/v1/agent/receipts/apt-fixture-op", headers=headers)
    assert terminal["status"] == "succeeded"
    assert terminal["result"] == outcome
    assert reopened.operation(body, headers) == (200, terminal)


@pytest.mark.parametrize("operation,update_rc,upgrade_rc,expected", [
    ("apt-update", 0, None, ["update", "dist-upgrade"]),
    ("apt-dist-upgrade", 0, 0, ["update", "dist-upgrade", "dist-upgrade"]),
    ("apt-dist-upgrade", 100, None, ["update"]),
    ("apt-dist-upgrade", 0, 100, ["update", "dist-upgrade"]),
])
def test_system_apt_keeps_native_sources_and_reports_only_eligible_updates(
    monkeypatch, tmp_path, operation, update_rc, upgrade_rc, expected,
):
    cfg = _config(tmp_path)
    calls = []

    def apt(argv, **kwargs):
        calls.append(argv)
        if argv[-1] == "update":
            return CompletedProcess(argv, update_rc)
        if "-s" in argv:
            return CompletedProcess(argv, 0, "Inst current [1] (2 repo)\nInst new-dependency (1 repo)\n")
        return CompletedProcess(argv, upgrade_rc)

    monkeypatch.setattr(system_apt.subprocess, "run", apt)
    result = system_apt.run(cfg, operation)
    assert [argv[-1] for argv in calls] == expected
    assert "APT::Update::Error-Mode=any" in calls[0]
    assert not any("Dir::" in arg for argv in calls for arg in argv)
    if upgrade_rc is not None:
        assert "-y" in calls[1] and "-s" not in calls[1]
        assert result["upgrade_rc"] == upgrade_rc
    assert result["update_rc"] == update_rc
    pusher = state_push.MCCStatePusher.__new__(state_push.MCCStatePusher)
    pusher.cfg = cfg
    state = pusher._apt_state(system_apt.time.time())
    assert state["checked_at_utc"].endswith("Z")
    if update_rc or upgrade_rc:
        assert result["status"] == state["status"] == "error"
        assert state["error_count"] == 1
    else:
        assert result["status"] == "ok"
        assert state["status"] == "updates_pending" and state["pending_regular"] == 1
        assert state["error_count"] == 0


def test_fresh_state_is_published_before_the_terminal_receipt(monkeypatch, tmp_path, capsys):
    from mcd_agent import api, config

    cfg = _config(tmp_path)
    monkeypatch.setattr(config, "load_config", lambda *args, **kwargs: cfg)
    monkeypatch.setattr(api, "registration_for_state", lambda path: {"generation": 5})
    monkeypatch.setattr(system_apt, "available", bool)
    monkeypatch.setattr(system_apt, "_apt", lambda *args, **kwargs: CompletedProcess(args, 0, ""))
    monkeypatch.setattr(system_apt.sys, "argv", ["system_apt", "apt-update", "--config", cfg.config_file_path,
                                               "--operation-id", "test-order", "--registration-generation", "5"])
    sent = []

    def send(cfg):
        assert not capsys.readouterr().out
        sent.append(system_apt.recent_state(cfg, system_apt.time.time()))
        return True, "ack"

    monkeypatch.setattr(state_push, "push_state_now", send)
    assert system_apt.main() == 0
    assert sent[0]["status"] == "ok"
    terminal = apt_jobs.terminal_from_output(capsys.readouterr().out)
    assert terminal["operation_id"] == "test-order" and terminal["result"]["update_rc"] == 0


def test_apt_receipt_waits_for_a_delivered_state_report(monkeypatch, tmp_path):
    from mcd_agent import api

    receipt_store = api.APIReceiptStore(tmp_path / "receipts")
    registration = {"host_uid": "fixture-host", "generation": 5}
    receipt = {**registration, "status": "succeeded", "operation": "apt-update", "operation_id": "apt-order"}
    receipt_store.put(receipt)
    calls = []

    def post(_registration, path, body, *, timeout):
        calls.append((path, body))
        return True, "http_200"

    monkeypatch.setattr(api, "post_registration_message", post)
    receipt_store.retry_pending(registration, state_delivered=False)
    assert calls == []
    receipt_store.retry_pending(registration, state_delivered=True)
    receipt_store.retry_pending(registration, state_delivered=True)
    assert calls == [("/api/v1/agent/receipts/apt-order", receipt)]
