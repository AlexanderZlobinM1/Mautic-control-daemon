"""Shared existing identity/state contract across supported migration endpoints."""
from pathlib import Path
from types import SimpleNamespace

from mcd_agent import discovery, inventory as inventory_module
from mcd_agent.instance_identity import read_instance_identity, write_instance_identity, write_instance_state, instance_state_path
from mcd_agent.inventory import InstanceInventory
from mcd_agent.models import DBConfig, MauticInstall
from mcd_agent.state_push import _wire_instance_identity, _wire_instance_state, _artifact_state_row


def _install(root, uid="allocated-uid"):
    return MauticInstall(instance_uid=uid, instance_code="7k4m2", name="example.test", root=str(root),
                         console_path=str(root / "bin/console"), primary_domain="example.test", domains=["example.test"],
                         db=DBConfig("localhost", 3306, "db_allocated", "usr_allocated", "fixture-only", ""))


def _config():
    return SimpleNamespace(discovery_roots=[], exclude_path_contains=[], supported_mautic_majors=[7], custom_instances=[])


def test_discovery_uses_existing_identity_without_minting_new_uid(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "application"
    (root / "bin").mkdir(parents=True)
    (root / "config").mkdir()
    (root / "bin/console").write_text("<?php\n")
    (root / "config/local.php").write_text("<?php return ['site_url'=>'https://example.test'];")
    write_instance_identity(root, instance_uid="allocated-uid", instance_code="7k4m2", primary_domain="example.test")
    monkeypatch.setattr(discovery, "_web_vhosts_from_server_configs", lambda: {str(root): ["example.test"]})
    monkeypatch.setattr(discovery, "_detect_mautic_major", lambda *a: 7)
    monkeypatch.setattr(discovery, "discover_runtime_instances", lambda **kw: [])
    found = discovery.discover_mautic([], [], [7], [])
    assert len(found) == 1
    assert found[0].instance_uid == "allocated-uid"
    assert found[0].instance_code == "7k4m2"
    assert read_instance_identity(root)["root"] == str(root)
    write_instance_state(root, profile="artifact", instance_uid="allocated-uid", instance_code="7k4m2", primary_domain="example.test", ownership_confirmed=True)
    assert discovery.discover_mautic([], [], [7], []) == []


def test_rescan_retains_artifact_while_excluding_it_from_scheduler_inventory(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "source"
    root.mkdir()
    install = _install(root)
    with InstanceInventory(str(tmp_path / "state.db")) as inv:
        inv._upsert_install(install)
        inv.conn.commit()
        write_instance_state(root, profile="artifact", instance_uid=install.instance_uid, instance_code=install.instance_code, primary_domain=install.primary_domain, ownership_confirmed=True)
        before = instance_state_path(root).read_bytes()
        monkeypatch.setattr(inventory_module, "discover_mautic", lambda *a: [])
        assert inv.rescan(_config()) == 0
        assert inv.list_instances() == []
        assert [(i.instance_uid, i.instance_code) for i in inv.list_all_instances()] == [("allocated-uid", "7k4m2")]
        assert inv.list_artifact_instances()[0].source == "artifact"
        assert instance_state_path(root).read_bytes() == before


def test_state_projection_keeps_exact_existing_markers_and_database_tuple(tmp_path):
    root = tmp_path.resolve() / "source"
    root.mkdir()
    install = _install(root)
    write_instance_state(root, profile="artifact", instance_uid=install.instance_uid, instance_code=install.instance_code, primary_domain=install.primary_domain, ownership_confirmed=True)
    wire = _wire_instance_identity(install, "selected-host")
    assert wire == {"instance_uid": "allocated-uid", "instance_code": "7k4m2", "database_name": "db_allocated", "database_user": "usr_allocated"}
    state = _wire_instance_state(install, wire)
    assert state["profile"] == "artifact" and state["status"] == "confirmed"
    assert state["ownership_confirmed"] is True
    artifact = _artifact_state_row(install, wire, state)
    assert artifact["instance_uid"] == "allocated-uid"
    assert artifact["root"] == str(root)
    assert artifact["instance_state"] == state


def test_malformed_existing_state_is_unknown_not_live_or_new_identity(tmp_path):
    root = tmp_path.resolve() / "source"
    root.mkdir()
    install = _install(root)
    path = instance_state_path(root)
    path.parent.mkdir(parents=True)
    path.write_text("{broken")
    state = _wire_instance_state(install, _wire_instance_identity(install, "host"))
    assert state["profile"] == "unknown" and state["status"] == "invalid"
    with InstanceInventory(str(tmp_path / "state.db")) as inv:
        inv._upsert_install(install)
        inv.conn.commit()
        assert inv.list_instances() == []
        assert inv.list_retired_instances()[0].instance_uid == install.instance_uid


def test_ordinary_state_push_retains_artifact_without_application_probes(tmp_path, monkeypatch):
    from test_contact_field_metadata_state import pusher_fixture, Store
    from mcd_agent import state_push
    root = tmp_path.resolve() / "source"
    root.mkdir()
    install = _install(root)
    write_instance_state(root, profile="artifact", instance_uid=install.instance_uid, instance_code=install.instance_code, primary_domain=install.primary_domain, ownership_confirmed=True)
    store = Store()
    store.list_runtime_sync = lambda prefix: [(key, value) for key, value in store.values.items() if key.startswith(prefix)]
    pusher = pusher_fixture(tmp_path, monkeypatch, store)
    def forbidden(*a, **kw):
        raise AssertionError("retired artifact must not run an application probe")
    monkeypatch.setattr(state_push, "collect_mautic_version", forbidden)
    monkeypatch.setattr(state_push, "_plugin_inventory_observation", forbidden)
    payload = pusher.build_payload(installs=[install], profile_name="fixture", now_ts=100, include_signals=False)
    assert payload["instances"] == []
    assert len(payload["artifacts"]) == 1
    artifact = payload["artifacts"][0]
    assert artifact["instance_uid"] == "allocated-uid"
    assert artifact["instance_code"] == "7k4m2"
    assert artifact["instance_state"]["profile"] == "artifact"
