from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from mcd_agent import instance_migrate, migration_database
from mcd_agent import migration_participant as migration


def test_target_scope_is_reserved_by_preflight_and_fenced_by_registration(tmp_path, monkeypatch):
    cfg = SimpleNamespace(state_db_path=str(tmp_path / "state.db"))
    registration = {"host_uid": "fixture-host", "generation": 1, "mcc_origin": "https://mcc.fixture.test",
                    "catalog_credential": "fixture"}
    target_root = tmp_path / "www" / "allocated" / "public_html"
    monkeypatch.setattr(instance_migrate, "MIGRATION_ROOT", tmp_path / "www")
    migration_id = str(uuid4())
    uid = str(uuid4())
    participant = migration.MigrationParticipant(cfg, registration, migration_id, "target", uid,
                                                 str(target_root), "selected.fixture.test")
    pin = "f" * 64
    calls = []

    def provider(_config, digest):
        assert digest == pin
        calls.append("pin")
        return Path("unused-fixture-artefact")

    monkeypatch.setattr(migration_database, "_provider", provider)
    monkeypatch.setattr(instance_migrate, "preflight_target_relay", lambda **_input: {"ok": True})
    monkeypatch.setattr("mcd_agent.nginx_external.prepare_registered_vhost",
                        lambda _config, operation, parameters, _registration: calls.append((operation, parameters)))
    monkeypatch.setattr(migration_database, "target_import_preflight",
                        lambda *_args: {"schema": migration_database.PREFLIGHT_RECEIPT, "status": "ready"})

    with pytest.raises(migration.MigrationRelayError, match="migration_participant_preflight_required"):
        participant.preflight_target_database()
    assert not calls
    assert participant.preflight_target(
        domains=["selected.fixture.test"], instance_code="00001", runtime="host", runtime_adapter="",
        install_type="zip", image_ref="", php_minor="8.3", target_db_name="fixture_db",
        target_db_user="fixture_user", os_catalog_sha256=pin,
    ) == {"ok": True}
    assert not target_root.exists()
    assert participant.preflight_target_database()["status"] == "ready"
    assert calls == ["pin", ("write_nginx_vhost", {"root": str(target_root), "domains": ["selected.fixture.test"],
                                                "php_version": "8.3"}), "pin"]

    current = {**registration, "generation": 2}
    protected = migration.MigrationParticipant(cfg, current, migration_id, "target", uid,
                                              str(target_root), "selected.fixture.test")
    with pytest.raises(migration.MigrationRelayError, match="migration_participant_binding_changed"):
        protected.preflight_target_database()
    assert calls == ["pin", ("write_nginx_vhost", {"root": str(target_root), "domains": ["selected.fixture.test"],
                                                "php_version": "8.3"}), "pin"]
