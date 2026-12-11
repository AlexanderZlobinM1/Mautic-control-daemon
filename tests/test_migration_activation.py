import json
from types import SimpleNamespace

import pytest
from mcd_agent import discovery, inventory as inventory_module
from mcd_agent.instance_identity import MIGRATION_TARGET_MARKER, write_instance_identity
from mcd_agent.inventory import InstanceInventory


def _fixture(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "target"
    neighbor = tmp_path.resolve() / "neighbor"
    for path in (root, neighbor):
        (path / "bin").mkdir(parents=True)
        (path / "config").mkdir()
        (path / "bin/console").write_text("<?php\n")
        (path / "config/local.php").write_text("<?php return [];")
    write_instance_identity(root, instance_uid="allocated-uid", instance_code="7k4m2", primary_domain="target.test")
    marker = root / MIGRATION_TARGET_MARKER
    raw = {"schema": "mcd-instance-migration-target-v1", "state": "in_progress", "phase": "target_prepared",
           "instance_uid": "allocated-uid", "instance_code": "7k4m2", "domains": ["target.test"]}
    marker.write_text(json.dumps(raw))
    monkeypatch.setattr(discovery, "_web_vhosts_from_server_configs", lambda: {str(root): ["target.test"], str(neighbor): ["neighbor.test"]})
    monkeypatch.setattr(discovery, "_detect_mautic_major", lambda *a: 7)
    monkeypatch.setattr(discovery, "discover_runtime_instances", lambda **kw: [])
    cfg = SimpleNamespace(discovery_roots=[], exclude_path_contains=[], supported_mautic_majors=[7], custom_instances=[])
    return root, neighbor, marker, raw, cfg


def test_target_is_unregistered_through_prepare_and_tls_until_explicit_final_rescan(tmp_path, monkeypatch):
    root, neighbor, marker, raw, cfg = _fixture(tmp_path, monkeypatch)
    with InstanceInventory(str(tmp_path / "state.db")) as inv:
        assert inv.rescan(cfg) == 1
        assert [i.root for i in inv.list_instances()] == [str(neighbor)]
        assert not inv.conn.execute("SELECT 1 FROM instances WHERE root=?", (str(root),)).fetchone()
        raw["phase"] = "target_tls_verified"
        marker.write_text(json.dumps(raw))
        assert inv.rescan(cfg) == 1  # daemon reconciliation is never activation
        assert marker.exists()
        assert inv.rescan(cfg, activate_verified_migrations=True) == 2
        assert not marker.exists()
        target = next(i for i in inv.list_instances() if i.root == str(root))
        assert target.instance_uid == "allocated-uid" and target.instance_code == "7k4m2"
    with InstanceInventory(str(tmp_path / "state.db")) as restarted:
        assert {i.root for i in restarted.list_instances()} == {str(root), str(neighbor)}


def test_final_rescan_cannot_activate_before_tls_or_with_conflicting_identity(tmp_path, monkeypatch):
    root, neighbor, marker, raw, cfg = _fixture(tmp_path, monkeypatch)
    with InstanceInventory(str(tmp_path / "state.db")) as inv:
        assert inv.rescan(cfg, activate_verified_migrations=True) == 1
        raw.update(phase="target_tls_verified", instance_uid="different-uid")
        marker.write_text(json.dumps(raw))
        assert inv.rescan(cfg, activate_verified_migrations=True) == 1
        assert marker.exists()
        assert [i.root for i in inv.list_instances()] == [str(neighbor)]


def test_failed_inventory_commit_never_retires_staging_fence(tmp_path, monkeypatch):
    root, neighbor, marker, raw, cfg = _fixture(tmp_path, monkeypatch)
    raw["phase"] = "target_tls_verified"
    marker.write_text(json.dumps(raw))
    with InstanceInventory(str(tmp_path / "state.db")) as inv:
        assert inv.rescan(cfg) == 1
        def fail(*a, **kw):
            raise RuntimeError("write failed")
        monkeypatch.setattr(inv, "_upsert_install", fail)
        with pytest.raises(RuntimeError, match="write failed"):
            inv.rescan(cfg, activate_verified_migrations=True)
        assert marker.exists()
        assert [i.root for i in inv.list_instances()] == [str(neighbor)]
