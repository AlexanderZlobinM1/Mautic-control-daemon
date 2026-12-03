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
    assert result["status"] == "pending"
    assert result["last_error"] == "patch_inventory_observation_pending"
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
    assert result["status"] == "pending"
    assert result["last_error"] == "patch_inventory_observation_pending"
    assert result["instances"] == ["instance-split"]
    assert store.get_runtime_sync(PATCH_INVENTORY_REFRESH_KEY)["uids"] == {
        "instance-split": "mautic-patch-plan-apply"
    }


def test_contract_schema_is_valid_json():
    path = Path(__file__).parents[1] / "mcd_agent/contracts/mcd-patch-inventory-v1.json"
    contract = json.loads(path.read_text(encoding="utf-8"))
    assert contract["$schema"].endswith("2020-12/schema")
    assert len(contract["oneOf"]) == 2


def _request(uid="instance-a", patch_id="PATCH-1", fingerprint=SHA_A, revision=1):
    return {"instance_uid": uid, "id": patch_id, "package_fingerprint": fingerprint, "request_revision": revision}


def test_targeted_scan_replay_after_restart_and_lost_mcc_cache(tmp_path):
    root = _root(tmp_path)
    (root / "plugins/demo.php").write_bytes(b"fixed")
    catalog = _catalog()
    catalog["patches"].append(_package(patch_id="PATCH-2"))
    store = daemon.TaskStore(str(tmp_path / "state.db"))
    def poll(uid):
        install = _install(root)
        install.instance_uid = uid
        return observe(install=install, mautic_version="7.2.3", install_type="composer",
                       catalog_raw=catalog, store=store)
    try:
        initial = poll("instance-b")
        poll("instance-a@legacy")
        (root / "plugins/demo.php").write_bytes(b"vulnerable")
        request = _request()
        catalog["targeted_rescans"] = [request, request]
        with patch("mcd_agent.patch_inventory.scan_patch", wraps=scan_patch) as scan:
            assert poll("instance-b") == initial
            result = poll("instance-a@legacy")
            assert [r["state"] for r in result["patches"]] == ["missing", "installed"]
            assert result["targeted_rescan_acks"] == [{**request, "status": "observed"}]
            assert scan.call_count == 1
            store.close()
            store = daemon.TaskStore(str(tmp_path / "state.db"))
            assert poll("instance-a@legacy") == result
            catalog["targeted_rescans"] = []
            assert "targeted_rescan_acks" not in poll("instance-a@legacy")
            catalog["targeted_rescans"] = [request]
            assert poll("instance-a@legacy") == result
            assert scan.call_count == 1
            catalog["targeted_rescans"] = [_request(fingerprint=SHA_B, revision=2)]
            assert poll("instance-a@legacy")["targeted_rescan_acks"][0]["status"] == "not_applicable"
            assert scan.call_count == 1
    finally:
        store.close()


def test_targeted_error_replayed_without_rescan_until_new_revision(tmp_path):
    root = _root(tmp_path)
    store = MemoryStore()
    args = dict(install=_install(root), mautic_version="7.2.3", install_type="composer",
                catalog_raw=_catalog(), store=store)
    known = observe(**args)
    args["catalog_raw"]["targeted_rescans"] = [_request()]
    with patch("mcd_agent.patch_inventory.scan_patch", side_effect=PermissionError("read failed")) as scan:
        failed = observe(**args)
        assert failed["last_known"] and failed["patches"] == known["patches"]
        assert failed["targeted_rescan_acks"] == [{**_request(), "status": "error"}]
        assert observe(**args) == failed
        assert scan.call_count == 1
    args["catalog_raw"]["targeted_rescans"] = [_request(revision=2)]
    retry = observe(**args)
    assert retry["status"] == "ok" and retry["targeted_rescan_acks"][0]["status"] == "observed"


@pytest.mark.parametrize("requests", [
    [_request()] * 257, [_request(uid="uid@other")], [_request(revision=True)],
    [_request(), _request(revision=2)], [{**_request(), "root": "/tmp"}],
])
def test_invalid_targeted_requests_are_rejected(requests):
    with pytest.raises(PatchInventoryError):
        normalize_catalog({**_catalog(), "targeted_rescans": requests})


def test_scan_does_not_consume_concurrent_operation(tmp_path):
    root = _root(tmp_path)
    store = MemoryStore()
    args = dict(install=_install(root), mautic_version="7.2.3", install_type="composer",
                catalog_raw=_catalog(), store=store)
    request_refresh(store, ["instance-a"], reason="patch_apply")
    def in_flight(*a, **kw):
        request_refresh(store, ["instance-b", "instance-a"], reason="patch_apply")
        return scan_patch(*a, **kw)
    with patch("mcd_agent.patch_inventory.scan_patch", side_effect=in_flight):
        observe(**args)
    assert set(store.get_runtime_sync(PATCH_INVENTORY_REFRESH_KEY)["uids"]) == {"instance-a", "instance-b"}
    observe(**args)
    assert set(store.get_runtime_sync(PATCH_INVENTORY_REFRESH_KEY)["uids"]) == {"instance-b"}


def test_unreadable_root_without_applicable_patches_does_not_require_files(tmp_path):
    args = dict(install=_install(tmp_path / "missing"), mautic_version="6.0.0", install_type="composer",
                catalog_raw=_catalog(), store=MemoryStore())
    with patch("mcd_agent.patch_inventory.application_root", side_effect=AssertionError):
        result = observe(**args)
    assert result["complete"] is True and result["patches"] == []
    assert observe(**{**args, "catalog_raw": {}}) == result


def test_container_reader_matches_native_evidence(tmp_path):
    import hashlib
    import shutil
    import subprocess
    php = shutil.which("php")
    if php is None:
        pytest.skip("PHP CLI required to execute the container reader")
    project = tmp_path.resolve()
    docroot = project / "docroot"
    docroot.mkdir()
    _root(docroot)
    file = docroot / "plugins/demo.php"
    file.write_bytes(b"fixed\n")
    package = _package()
    package["detection"]["fixed"] += [
        {"kind": "sha256", "path": "plugins/demo.php", "expected_sha256": hashlib.sha256(file.read_bytes()).hexdigest()},
        {"kind": "path_state", "path": "plugins/absent", "expected_state": "absent"},
    ]
    install = _install(project / "metadata")
    install.runtime = "docker"
    catalog = _catalog(package=package)
    descriptor = SimpleNamespace(
        has_capability=lambda key: key == "console", runtime_plugins_path=str(docroot / "plugins"),
        console_path=str(docroot / "bin/console"),
        docker_exec_prefix=lambda: ["docker", "exec", "--user", "33", "--workdir", str(project),
                                    "fixture", php, str(docroot / "bin/console")],
    )
    run = subprocess.run
    def exec_php(argv, **kwargs):
        assert argv[:9] == ["docker", "exec", "-i", "--user", "33", "--workdir", str(project), "fixture", php]
        return run(argv[8:], cwd=project, **kwargs)
    args = dict(install=install, mautic_version="7.2.3", install_type="composer", catalog_raw=catalog, store=MemoryStore())
    with patch("mcd_agent.patch_inventory.descriptor_for_root", return_value=descriptor), patch(
        "mcd_agent.patch_inventory.subprocess.run", side_effect=exec_php
    ) as reader:
        result = observe(**args)
        assert result["status"] == "ok", result.get("scan_error")
        native = scan_patch(normalize_catalog(catalog)["patches"][0], root=docroot, db=None)
        assert result["patches"] == [native] and native["state"] == "installed"
        assert observe(**args) == result and reader.call_count == 1
        file.unlink()
        file.symlink_to(project / "outside")
        (project / "outside").write_bytes(b"fixed\n")
        request_refresh(args["store"], ["instance-a"], reason="patch_apply")
        error = observe(**args)
        assert error["status"] == "error" and error["patches"] == [native]
        assert observe(**args) == error and reader.call_count == 2


def test_ordinary_push_repopulates_receiver_from_durable_observation(tmp_path, monkeypatch):
    from dataclasses import replace
    from io import BytesIO
    from mcd_agent import state_push
    from mcd_agent.config import load_config
    from mcd_agent.models import MauticInstall

    path = tmp_path / "mcd.toml"
    path.write_text("")
    cfg = load_config(str(path), allow_recover_from_mcc=False)
    signing = {"result_signing_key_path": ""} if hasattr(cfg, "result_signing_key_path") else {}
    cfg = replace(
        cfg, state_db_path=str(tmp_path / "state.db"), patch_inventory_catalog=_catalog(),
        mcc_push_enabled=True, mcc_url="http://127.0.0.1", mcc_token="fixture",
        mcc_push_on_change=False, **signing,
    )
    root = _root(tmp_path)
    (root / "plugins/demo.php").write_bytes(b"fixed")
    inst = MauticInstall("instance-a", "fixture", str(root), str(root / "bin/console"), install_type="composer")
    # Isolate host probes and control-plane actions from the state-push test.
    for name in ("collect_inventory", "collect_signed_inventory", "external_component_capability_projection",
                 "_plugin_inventory_observation", "_detect_sender_profile", "collect_message_queue_snapshot",
                 "read_logical_issues_snapshot", "backup_state_for_push", "backup_profile_for_push",
                 "backup_profile_sync_payload", "collect_maintenance_state", "collect_mautic_install_readiness",
                 "read_scenario_runtime", "_runtime_overrides_for_state_push", "_read_pending_instance_change_events",
                 "_observe_mautic_version_change", "mark_state_snapshot_push_result_mysql",
                 "resolve_agent_identity", "drain_upgrade_evidence_outbox"):
        if hasattr(state_push, name):
            monkeypatch.setattr(state_push, name, lambda *a, **kw: {})
    monkeypatch.setattr(state_push, "state_identity_payload", lambda cfg: {"agent_id": "test", "host_fingerprint": "test"})
    monkeypatch.setattr(state_push, "collect_mautic_version", lambda *a, **kw: "7.2.3")
    cls = state_push.MCCStatePusher
    for name in ("_execute_pending_control_jobs", "_apt_state", "_cluster_db_state", "_state_backend_payload",
                 "_cluster_assets_payload", "_store_state_snapshot"):
        monkeypatch.setattr(cls, name, lambda *a, **kw: {})
    monkeypatch.setattr(state_push.InstanceSizeCache, "collect", lambda *a, **kw: {})
    received = {}
    def receive(req, **kw):
        assert req.full_url.endswith("/api/v1/agent/state") and req.get_method() == "POST"
        envelope = json.loads(req.data)
        fact = envelope["instances"][0]["patch_inventory"]
        assert fact == envelope["patch_inventory_observations"][0]
        received[fact["instance_uid"]] = fact
        return BytesIO(b"{}")
    monkeypatch.setattr(state_push.request, "urlopen", receive)
    with patch("mcd_agent.patch_inventory.scan_patch", wraps=scan_patch) as scan:
        for iteration in range(2):
            # Simulate both a restarted agent and a receiver that lost its row.
            store = daemon.TaskStore(cfg.state_db_path)
            try:
                pusher = cls(cfg, runtime_store=store)
                now = 100000 * (1 + iteration)
                payload = pusher.build_payload(installs=[inst], profile_name="fixture", now_ts=now, include_signals=False)
                assert pusher.should_push(now, payload)[0]
                assert pusher.send(payload)[0]
                pusher.mark_pushed(now, payload)
                assert received["instance-a"]["patches"][0]["state"] == "installed"
                if iteration == 0:
                    previous = received.pop("instance-a")
                else:
                    assert received["instance-a"] == previous
                assert scan.call_count == 1
            finally:
                store.close()


def test_cold_targeted_request_defers_other_first_observations(tmp_path):
    root = _root(tmp_path)
    catalog = {**_catalog(), "targeted_rescans": [_request()]}
    catalog["patches"].append(_package(patch_id="PATCH-2"))
    args = dict(install=_install(root), mautic_version="7.2.3", install_type="composer",
                catalog_raw=catalog, store=MemoryStore())
    with patch("mcd_agent.patch_inventory.scan_patch", wraps=scan_patch) as scan:
        scoped = observe(**args)
        assert [p["id"] for p in scoped["patches"]] == ["PATCH-1"]
        assert scoped["status"] == "ok" and not scoped["complete"]
        assert scoped["targeted_rescan_acks"][0]["status"] == "observed"
        assert scan.call_count == 1
        completed = observe(**args)
        assert completed["complete"] and len(completed["patches"]) == 2
        assert [call.args[0]["id"] for call in scan.call_args_list] == ["PATCH-1", "PATCH-2"]
        assert observe(**args) == completed and scan.call_count == 2


def test_read_only_and_unscoped_operations_do_not_dirty_host():
    from mcd_agent.state_push import mark_patch_inventory_after_change
    store = MemoryStore()
    cfg = SimpleNamespace()
    assert mark_patch_inventory_after_change(cfg, reason="plugins-list", runtime_store=store) == []
    assert mark_patch_inventory_after_change(cfg, reason="mautic-upgrade-policy", runtime_store=store) == []
    assert store.values == {}


def test_catalog_retains_targeted_requests_across_runtime_config_reload(tmp_path):
    from mcd_agent.config import load_config

    config = tmp_path / "mcd.toml"
    config.write_text('[profile]\nname = "custom"\n')
    previous = {}
    for requests in ([], [_request()], []):
        cfg = load_config(str(config), allow_recover_from_mcc=False)
        catalog = {**_catalog(), "targeted_rescans": requests}
        current = {"patch_inventory_catalog": catalog}
        daemon._persist_resolved_runtime_to_config(cfg, previous, current, {}, full_snapshot=True)
        assert load_config(str(config), allow_recover_from_mcc=False).patch_inventory_catalog == catalog
        previous = current
