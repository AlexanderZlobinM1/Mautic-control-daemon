from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from mcd_agent import daemon
from mcd_agent.patch_inventory import (
    PATCH_INVENTORY_REFRESH_KEY,
    PatchInventoryError,
    _db_evidence,
    normalize_catalog,
    observe,
    request_daily_refresh_if_due,
    request_full_reconciliation_refresh,
    request_refresh,
    runtime_key,
    scan_patch,
)
from mcd_agent.state_push import stable_change_payload, sync_patch_inventory_after_operation


SHA_A = "sha256:" + "a" * 64
SHA_B = "sha256:" + "b" * 64


class MemoryStore:
    def __init__(self, values=None):
        self.values = dict(values or {})

    def get_runtime_sync(self, key):
        return self.values.get(key)

    def put_runtime_sync(self, key, value):
        self.values[key] = dict(value)

    def delete_runtime_sync(self, keys):
        for key in keys:
            self.values.pop(key, None)


def _root(tmp_path: Path) -> Path:
    for name in ("app", "plugins", "bin"):
        (tmp_path / name).mkdir()
    (tmp_path / "bin/console").write_text("#!/bin/sh\n", encoding="utf-8")
    return tmp_path


def _package(*, patch_id="PATCH-1", fingerprint=SHA_A, versions=None, install_types=None):
    return {
        "id": patch_id,
        "enabled": True,
        "package_fingerprint": fingerprint,
        "applicability": {
            "mautic_versions": versions or ["7.2.3"],
            "install_types": install_types or ["composer"],
        },
        "detection": {
            "vulnerable": [
                {"kind": "exact_count", "path": "plugins/demo.php", "needle": "vulnerable", "expected_count": 1}
            ],
            "fixed": [
                {"kind": "exact_count", "path": "plugins/demo.php", "needle": "fixed", "expected_count": 1}
            ],
        },
    }


def _catalog(*, package=None, revision=1, rescan_revision=0):
    return {
        "schema": "mcd-patch-inventory-catalog-v1",
        "revision": revision,
        "sha256": SHA_B,
        "rescan_revision": rescan_revision,
        "patches": [package or _package()],
    }


def _install(root: Path):
    return SimpleNamespace(instance_uid="instance-a", root=str(root), db=None)


@pytest.mark.parametrize(
    ("content", "expected"),
    [(b"fixed\n", "installed"), (b"vulnerable\n", "missing"), (b"other\n", "unknown")],
)
def test_file_signatures_classify_only_unambiguous_state(tmp_path, content, expected):
    root = _root(tmp_path)
    (root / "plugins/demo.php").write_bytes(content)
    result = scan_patch(normalize_catalog(_catalog())["patches"][0], root=root, db=None)
    assert result["state"] == expected
    assert result["evidence_digest"].startswith("sha256:")


def test_file_mixed_signature_is_unknown(tmp_path):
    root = _root(tmp_path)
    package = _package()
    package["detection"] = {
        "vulnerable": [{"kind": "path_state", "path": "plugins/old.php", "expected_state": "present"}],
        "fixed": [{"kind": "path_state", "path": "plugins/new.php", "expected_state": "present"}],
    }
    (root / "plugins/old.php").write_text("old", encoding="utf-8")
    (root / "plugins/new.php").write_text("new", encoding="utf-8")
    result = scan_patch(normalize_catalog(_catalog(package=package))["patches"][0], root=root, db=None)
    assert result["state"] == "unknown"


def test_db_signatures_classify_installed_missing_and_mixed(tmp_path):
    root = _root(tmp_path)
    package = _package()
    package["detection"] = {
        "vulnerable": [{"kind": "db", "predicate": "table_exists", "table": "old_table"}],
        "fixed": [{"kind": "db", "predicate": "table_exists", "table": "new_table"}],
    }
    normalized = normalize_catalog(_catalog(package=package))["patches"][0]
    db = SimpleNamespace()

    def classify(matches):
        def fake(_db, predicate):
            matched = predicate["table"] in matches
            return matched, {"kind": "db", "table": predicate["table"], "matched": matched}
        with patch("mcd_agent.patch_inventory._db_evidence", side_effect=fake):
            return scan_patch(normalized, root=root, db=db)["state"]

    assert classify({"new_table"}) == "installed"
    assert classify({"old_table"}) == "missing"
    assert classify({"old_table", "new_table"}) == "unknown"


def test_db_row_count_is_bounded_and_parameterized():
    class Cursor:
        query = ""
        values = ()

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def execute(self, query, values):
            self.query = query
            self.values = values

        def fetchone(self):
            return {"count": 2}

    class Connection:
        def __init__(self, cursor):
            self._cursor = cursor

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def cursor(self):
            return self._cursor

    cursor = Cursor()
    db = SimpleNamespace(cfg=SimpleNamespace(table_prefix="mt_"), _connect=lambda: Connection(cursor))
    predicate = normalize_catalog(
        _catalog(
            package={
                **_package(),
                "detection": {
                    "vulnerable": [{"kind": "db", "predicate": "table_exists", "table": "{prefix}old"}],
                    "fixed": [{
                        "kind": "db", "predicate": "row_count", "table": "{prefix}rows",
                        "comparison": "eq", "expected_count": 2, "max_rows": 5,
                        "filters": [{"column": "state", "op": "eq", "value": "fixed"}],
                    }],
                },
            }
        )
    )["patches"][0]["detection"]["fixed"][0]
    matched, evidence = _db_evidence(db, predicate)
    assert matched is True
    assert "LIMIT 6" in cursor.query
    assert "fixed" not in cursor.query
    assert cursor.values == ("fixed",)
    assert evidence["bounded"] is True


def test_catalog_rejects_arbitrary_sql_and_non_applicable_package_is_not_scanned(tmp_path):
    package = _package(versions=["6.0.0"])
    package["detection"]["fixed"] = [{"kind": "db", "predicate": "sql", "table": "leads", "sql": "DELETE"}]
    with pytest.raises(PatchInventoryError, match="predicate_invalid"):
        normalize_catalog(_catalog(package=package))

    root = _root(tmp_path)
    store = MemoryStore()
    with patch("mcd_agent.patch_inventory.scan_patch") as scan:
        result = observe(
            install=_install(root), mautic_version="7.2.3", install_type="composer",
            catalog_raw=_catalog(package=_package(versions=["6.0.0"])), store=store,
        )
    scan.assert_not_called()
    assert result["patches"] == []


def test_fingerprint_change_rescans_but_ordinary_state_push_does_not(tmp_path):
    root = _root(tmp_path)
    (root / "plugins/demo.php").write_bytes(b"fixed\n")
    store = MemoryStore()
    first = observe(
        install=_install(root), mautic_version="7.2.3", install_type="composer",
        catalog_raw=_catalog(), store=store,
    )
    assert first["scan_reason"] == "initial"
    with patch("mcd_agent.patch_inventory.scan_patch", wraps=scan_patch) as scan:
        observe(
            install=_install(root), mautic_version="7.2.3", install_type="composer",
            catalog_raw=_catalog(revision=2), store=store,
        )
        scan.assert_not_called()
        observe(
            install=_install(root), mautic_version="7.2.3", install_type="composer",
            catalog_raw=_catalog(package=_package(fingerprint=SHA_B), revision=3), store=store,
        )
        assert scan.call_count == 1


def test_fingerprint_change_scans_only_changed_applicable_package(tmp_path):
    root = _root(tmp_path)
    (root / "plugins/demo.php").write_bytes(b"fixed\n")
    store = MemoryStore()
    catalog = _catalog()
    catalog["patches"].append(_package(patch_id="PATCH-2", fingerprint=SHA_B))
    observe(
        install=_install(root), mautic_version="7.2.3", install_type="composer",
        catalog_raw=catalog, store=store,
    )
    changed = _catalog(package=_package(fingerprint=SHA_B), revision=2)
    changed["patches"].append(_package(patch_id="PATCH-2", fingerprint=SHA_B))
    with patch("mcd_agent.patch_inventory.scan_patch", wraps=scan_patch) as scan:
        result = observe(
            install=_install(root), mautic_version="7.2.3", install_type="composer",
            catalog_raw=changed, store=store,
        )
    assert scan.call_count == 1
    assert scan.call_args.args[0]["id"] == "PATCH-1"
    assert [row["id"] for row in result["patches"]] == ["PATCH-1", "PATCH-2"]


def test_scan_error_preserves_last_known_and_keeps_dirty_for_retry(tmp_path):
    root = _root(tmp_path)
    (root / "plugins/demo.php").write_bytes(b"fixed\n")
    store = MemoryStore()
    previous = observe(
        install=_install(root), mautic_version="7.2.3", install_type="composer",
        catalog_raw=_catalog(), store=store,
    )
    request_refresh(store, ["instance-a"], reason="patch_apply")
    with patch("mcd_agent.patch_inventory.scan_patch", side_effect=PermissionError("denied")):
        failed = observe(
            install=_install(root), mautic_version="7.2.3", install_type="composer",
            catalog_raw=_catalog(), store=store,
        )
    assert failed["status"] == "error"
    assert failed["complete"] is False
    assert failed["last_known"] is True
    assert failed["patches"] == previous["patches"]
    assert failed["dirty"] is True
    assert store.get_runtime_sync(PATCH_INVENTORY_REFRESH_KEY)["uids"]["instance-a"] == "patch_apply"


def test_rescan_revision_dirty_operation_and_daily_full_are_the_only_rescan_markers(tmp_path):
    root = _root(tmp_path)
    (root / "plugins/demo.php").write_bytes(b"fixed\n")
    store = MemoryStore()
    observe(
        install=_install(root), mautic_version="7.2.3", install_type="composer",
        catalog_raw=_catalog(), store=store,
    )
    changed = observe(
        install=_install(root), mautic_version="7.2.3", install_type="composer",
        catalog_raw=_catalog(rescan_revision=1), store=store,
    )
    assert changed["rescan_revision"] == 1
    assert request_full_reconciliation_refresh(store, ["instance-a"], reconciliation_day=None) is False
    assert request_full_reconciliation_refresh(store, ["instance-a"], reconciliation_day="2026-12-02") is True
    assert store.get_runtime_sync(PATCH_INVENTORY_REFRESH_KEY)["uids"]["instance-a"] == "daily_full_reconciliation"


def test_stable_daily_refresh_is_staggered_and_once_per_day():
    store = MemoryStore()
    assert request_daily_refresh_if_due(
        store, ["instance-a"], host_key="farm-a", now_ts=86_399
    ) is True
    assert request_daily_refresh_if_due(
        store, ["instance-a"], host_key="farm-a", now_ts=86_399
    ) is False


def test_observation_timestamps_do_not_trigger_change_only_pushes():
    observation = {
        "schema": "mcd-patch-inventory-observation-v1", "instance_uid": "instance-a", "root": "/a",
        "catalog_revision": 1, "catalog_sha256": SHA_A, "status": "ok", "complete": True,
        "last_known": False, "rescan_revision": 0, "scan_reason": "initial", "dirty": False,
        "patches": [], "observed_at_utc": "2026-12-02T10:00:00Z",
        "last_known_observed_at_utc": "2026-12-02T10:00:00Z", "scan_error": None,
    }
    first = {"patch_inventory_observations": [observation], "instances": [{"patch_inventory": observation}]}
    second_observation = {**observation, "observed_at_utc": "2026-12-02T10:01:00Z"}
    second = {"patch_inventory_observations": [second_observation], "instances": [{"patch_inventory": second_observation}]}
    assert stable_change_payload(first) == stable_change_payload(second)


def test_desired_state_delta_preserves_catalog_until_explicit_tombstone():
    class DeltaStore(MemoryStore):
        pass

    store = DeltaStore(
        {
            "mcc_runtime_desired_state": {
                "revision": 1,
                "runtime_overrides": {"patch_inventory_catalog": _catalog(), "jobs_max_workers": 4},
                "instance_desired_states": {},
            }
        }
    )
    merged = daemon._normalize_runtime_delta_response(
        store,
        {
            "status": "ok", "delivery_mode": "delta", "runtime_overrides": {"jobs_max_workers": 5},
            "desired_state": {"revision": 2, "scope_key": "host-a", "tombstones": []},
        },
    )
    assert merged["runtime_overrides"]["patch_inventory_catalog"] == _catalog()
    removed = daemon._normalize_runtime_delta_response(
        store,
        {
            "status": "ok", "delivery_mode": "delta", "runtime_overrides": {},
            "desired_state": {
                "revision": 3, "scope_key": "host-a", "tombstones": [{"key": "patch_inventory_catalog"}],
            },
        },
    )
    assert "patch_inventory_catalog" not in removed["runtime_overrides"]


def test_post_operation_refresh_marks_only_target_and_uses_fast_state_push(tmp_path):
    store = MemoryStore()
    cfg = SimpleNamespace(state_db_path=str(tmp_path / "state.db"))
    installs = [
        SimpleNamespace(instance_uid="instance-a", root="/a"),
        SimpleNamespace(instance_uid="instance-b", root="/b"),
    ]

    class Inventory:
        def __init__(self, _path):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def list_instances(self):
            return installs

    with patch("mcd_agent.state_push.InstanceInventory", Inventory), patch(
        "mcd_agent.state_push.ensure_seeded"
    ), patch("mcd_agent.state_push.push_state_now", return_value=(True, "ok")) as push:
        result = sync_patch_inventory_after_operation(
            cfg, reason="patch_apply", instance_uid="instance-b", runtime_store=store
        )
    assert result["status"] == "ok"
    assert result["instances"] == ["instance-b"]
    assert store.get_runtime_sync(PATCH_INVENTORY_REFRESH_KEY)["uids"] == {"instance-b": "patch_apply"}
    assert push.call_args.kwargs["include_signals"] is False


def test_post_operation_refresh_binds_split_application_root(tmp_path):
    store = MemoryStore()
    project = tmp_path / "project"
    application = project / "docroot"
    for path in (project / "bin", application / "app", application / "plugins"):
        path.mkdir(parents=True, exist_ok=True)
    (project / "bin/console").write_text("fixture", encoding="utf-8")
    (project / "composer.json").write_text("{}", encoding="utf-8")
    cfg = SimpleNamespace(state_db_path=str(tmp_path / "state.db"))
    installs = [SimpleNamespace(instance_uid="instance-split", root=str(project))]

    class Inventory:
        def __init__(self, _path):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return None
        def list_instances(self):
            return installs

    with patch("mcd_agent.state_push.InstanceInventory", Inventory), patch(
        "mcd_agent.state_push.ensure_seeded"
    ), patch("mcd_agent.state_push.push_state_now", return_value=(True, "ok")):
        result = sync_patch_inventory_after_operation(
            cfg, reason="mautic-patch-plan-apply", root=str(application), runtime_store=store
        )
    assert result["status"] == "ok"
    assert result["instances"] == ["instance-split"]
    assert store.get_runtime_sync(PATCH_INVENTORY_REFRESH_KEY)["uids"] == {
        "instance-split": "mautic-patch-plan-apply"
    }


def test_contract_schema_is_valid_json():
    path = Path(__file__).parents[1] / "mcd_agent/contracts/mcd-patch-inventory-v1.json"
    contract = json.loads(path.read_text(encoding="utf-8"))
    assert contract["$schema"].endswith("2020-12/schema")
    assert len(contract["oneOf"]) == 2
