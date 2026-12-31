from hashlib import sha256
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from mcd_agent import migration_database as database


def test_native_import_binds_provider_archive_profile_and_local_password(tmp_path, monkeypatch):
    stage = tmp_path / "stage"
    stage.mkdir(mode=0o700)
    provider = tmp_path / "provider.sh"
    archive = b"fixture database package"
    digest = sha256(archive).hexdigest()
    pin = "f" * 64
    migration = str(uuid4())
    profile = {"schema": database.PREFLIGHT_RECEIPT, "status": "ready", "threads": 4,
               "queries_per_transaction": 50, "read_only": False, "selection": "cpu_and_connection_headroom"}
    binding = {"operation_id": migration, "target_db_name": "fixture_db", "target_db_user": "fixture_user",
               "target_root": "/var/www/fixture/public_html", "instance_uid": "fixture",
               "instance_code": "00001", "domains": ["fixture.test"]}
    actual_report = {"schema": database.IMPORT_RECEIPT, "status": "succeeded", "format": "mydumper",
                     "target_database": "fixture_db", "package_sha256": "sha256:" + digest,
                     "threads": 4, "queries_per_transaction": 50}
    provider.write_text(
        '#!/bin/sh\n'
        'test "$1" = --operation || exit 1\n'
        'case "$2" in\n'
        'target-import-preflight) printf "%s\\n" \'' + json.dumps(profile) + '\' ;;\n'
        'target-import-database)\n'
        '    test "$MCC_MIGRATION_DB_PASSWORD_B64" = "Zml4dHVyZS1vbmx5" || exit 1\n'
        '    test "$(cat)" = "fixture database package" || exit 1\n'
        '    printf "%s\\n" \'' + json.dumps(actual_report) + '\' ;;\n'
        '*) exit 1 ;;\n'
        'esac\n'
    )
    monkeypatch.setattr(database.scenario_sync, "local_scenario", lambda *_args: {
        "version": "1.0.13", "path": str(provider),
        "pin": {"scenario_catalog_integrity": {"sha256": "sha256:" + pin}},
    })
    observed = []

    def receive(target):
        observed.append(target)
        target.write_bytes(archive)
        target.chmod(0o600)
        return {"sha256": digest}

    relay = SimpleNamespace(stream="database", migration_id=migration, receive=receive, time_left=lambda: 5)
    assert database.target_import_preflight(None, pin) == profile
    with pytest.raises(database.MigrationRelayError, match="migration_database_catalog_pin_mismatch"):
        database.import_instance_database(None, relay, stage, "a" * 64, binding, profile, local_password="fixture-only")
    assert not observed
    transfer, receipt = database.import_instance_database(None, relay, stage, pin, binding, profile,
                                                          local_password="fixture-only")
    assert receipt == actual_report and transfer["sha256"] == digest
    assert len(observed) == 1
