from contextlib import closing
import json
from pathlib import Path

import pytest

from mcd_agent import api_runtime_update, apt_jobs, daemon, system_apt
from mcd_agent.api import APIError, MCDAPIService
from mcd_agent.enrollment import EnrollmentResult
from mcd_mautic_queue_provider.state import HybridTaskStore
from mcd_scheduler_core.model import COMMAND_SEPARATOR
from test_mcd_api import _config


@pytest.mark.parametrize("upgrade_registration", [False, True])
def test_registered_runtime_update_replays_one_host_queue_request(monkeypatch, tmp_path, upgrade_registration):
    cfg = _config(tmp_path)
    cfg.command_timeout_sec = 10
    service = MCDAPIService(cfg)
    service.credentials.install_registration(
        EnrollmentResult(
            "registration", "fixture-host", "fixture-agent", 5,
            "https://fixture-agent.example/api/v1/agent", "enrolled",
            "https://mcc.example", "fixture-state", "fixture-catalog",
        ), "fixture-inbound",
    )
    if upgrade_registration:
        # Agents enrolled before runtime-update was added retain their existing bearer.
        with service.credentials._connection(write=True) as conn:
            capabilities, = conn.execute(
                "SELECT capabilities_json FROM api_credentials WHERE revoked_at IS NULL",
            ).fetchone()
            conn.execute(
                "UPDATE api_credentials SET capabilities_json=? WHERE revoked_at IS NULL",
                (json.dumps([name for name in json.loads(capabilities) if name != "runtime-update"]),),
            )
    monkeypatch.setattr(api_runtime_update, "available", lambda cfg, registration: bool(registration))
    monkeypatch.setattr(system_apt, "available", lambda registration: False)
    headers = {"Authorization": "Bearer fixture-inbound"}
    body = {
        "schema": "mcd-agent-operation-request-v1", "operation": "runtime-update",
        "operation_id": "update-op", "run_id": "mcc-run", "idempotency_key": "update-key",
        "scope": {"host_uid": "fixture-host"}, "input": {}, "artifact_pins": [],
    }

    _, caps = service.request("GET", "/api/v1/agent/capabilities", headers=headers)
    assert caps["api_capabilities"]["host_operations"] == ["runtime-update"]
    for _ in range(2):
        status, receipt = service.request("POST", "/api/v1/agent/operations", body=body, headers=headers)
        assert status == 202 and receipt["status"] == "queued" and receipt["run_id"] == "mcc-run"

    launcher = []
    monkeypatch.setattr(daemon, "_submit_if_slot", lambda **kwargs: launcher.append(kwargs) or True)
    with closing(HybridTaskStore(cfg.state_db_path, cfg)) as store:
        row, = store.pending_manual_requests(apt_jobs.host_task_root(cfg.state_db_path))
        assert row["command_str"].split(COMMAND_SEPARATOR) == [
            "/usr/bin/mcd-runtime-updater", "--operation-id", "update-op", "--registration-generation", "5",
        ]
        daemon._dispatch_host_manual_requests(config=cfg, store=store, running={}, popens={})
        assert launcher[0]["manual_request_id"] == row["id"]
        assert store.get_manual_request_status(row["id"]) == "launched"
        stdout = Path(launcher[0]["stdout_path"])
        stdout.write_text(json.dumps({
            "operation_id": "update-op", "status": "deferred", "reason": "backup_in_progress",
        }))
        store.finish_manual_request(row["id"], "done")
    reopened = MCDAPIService(cfg)
    _, terminal = reopened.request("GET", "/api/v1/agent/receipts/update-op", headers=headers)
    assert terminal["status"] == "succeeded"
    assert terminal["result"] == {"outcome": "deferred", "reason": "backup_in_progress"}
    assert reopened.request("POST", "/api/v1/agent/operations", body=body, headers=headers) == (200, terminal)

    rotated, _ = reopened.credentials.issue_credential(
        host_uid="fixture-host", capabilities=["runtime-update"],
    )
    with pytest.raises(APIError, match="receipt_not_found"):
        reopened.request(
            "GET", "/api/v1/agent/receipts/update-op", headers={"Authorization": f"Bearer {rotated}"},
        )
