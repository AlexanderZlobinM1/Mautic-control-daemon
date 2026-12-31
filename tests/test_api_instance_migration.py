from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from mcd_agent import api_instance_migration, instance_migrate, migration_participant, scenario_sync
from test_registered_instance_scenarios import _body, _worker, bound_controller, DOMAIN


def test_source_probe_uses_normal_registered_queue_and_scoped_receipt(monkeypatch, bound_controller):
    service, cfg, headers = bound_controller
    migration = str(uuid4())
    fixture_root = str(Path(cfg.state_db_path).parent / "app")
    monkeypatch.setattr(scenario_sync, "migration_provider_operations", lambda _cfg: {
        "source-database", "target-import-preflight", "target-import-database", "target-staging-cleanup",
        "target-issue-certificate",
    })
    monkeypatch.setattr(migration_participant, "load_cached_install", lambda _cfg, *, instance_uid:
                        SimpleNamespace(instance_uid=instance_uid, root=fixture_root, primary_domain=DOMAIN))
    observed = []

    def probe(_cfg, *, selector):
        observed.append(selector)
        return {"schema": "mcd-instance-migration-source-probe-v1", "ok": True, "instance": {"instance_uid": selector}}

    monkeypatch.setattr(instance_migrate, "collect_source_probe", probe)
    common = {"migration_id": migration, "role": "source", "phase": "source-probe"}
    body = _body(api_instance_migration.OPERATION, "fixture-probe", **common)
    body["input"]["expected_root"] = fixture_root
    body["run_id"] = migration
    receipt = _worker(monkeypatch, service, cfg, headers, body)
    assert receipt["status"] == "succeeded"
    result = receipt["result"]["migration"]
    assert result["instance_uid"] == DOMAIN and result["native_receipt"]["ok"]
    assert result["mutation_state"] == "untouched" and result["schema"] == api_instance_migration.SCHEMA
    assert service.operation(body, headers)[1] == receipt
    assert observed == [DOMAIN]


def test_migration_with_database_support_but_no_certificate_provider_does_not_enqueue(monkeypatch, bound_controller):
    service, _cfg, headers = bound_controller
    monkeypatch.setattr(scenario_sync, "migration_provider_operations", lambda _cfg: {
        "source-database", "target-import-preflight", "target-import-database", "target-staging-cleanup",
    })
    migration = str(uuid4())
    body = _body(api_instance_migration.OPERATION, "fixture-probe", migration_id=migration,
                 role="source", phase="source-probe")
    body["run_id"] = migration
    status, rejected = service.operation(body, headers)
    assert status == 422 and rejected["error_code"] == "migration_provider_unavailable"
