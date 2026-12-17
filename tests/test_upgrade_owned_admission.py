import hashlib
import os
import json
import tempfile
from pathlib import Path

import pytest

from test_cached_mautic_context import populated
from test_unified_patch_catalog import catalog_fixture
from mcd_agent import cli
from mcd_agent.inventory import InstanceInventory
from mcd_agent.maintenance_mode import instance_maintenance
from mcd_agent.scenario_command_runtime import _run_once, _bind_upgrade_context
from mcd_agent.mautic_upgrade_runtime import admission, owns_admission, UpgradeAdmissionError


def owned_fixture(tmp_path, monkeypatch):
    config, installs = populated(tmp_path, monkeypatch)
    config.scheduler_pause_flag_path = str(tmp_path / "scheduler.pause")
    config.mcc_url = "https://example.invalid"
    for index, install in enumerate(installs):
        install.primary_domain = f"fixture-{index}.invalid"
        with InstanceInventory(config.state_db_path) as inventory:
            with inventory.conn:
                inventory._upsert_install(install)
    monkeypatch.setattr("mcd_agent.update_admission._pid_start_time", lambda pid: 1234 if pid == os.getpid() else None)
    monkeypatch.setattr("mcd_agent.maintenance_mode.focused_running_observation", lambda *a: {
        "running_tasks": {"tracked": 0, "external": 0, "sql": 0},
        "running_observation_complete": True, "drained": True, "observation_error": ""})
    record = {"rules": {"module": {"id": "mautic-upgrade"},
        "execution": {"operation_id": "command.inputs.run_id"}},
        "catalog_sha256": "c" * 64, "bundle_manifest_sha256": "b" * 64}
    value = {"instance_uid": installs[0].instance_uid, "run_id": "owned-upgrade-fixture"}
    def job(operation):
        def execute():
            _bind_upgrade_context(config, record, value,
                {"source_version": "7.2.3", "application_root": installs[0].root,
                 "project_root": installs[0].root, "console_relative_path": "bin/console",
                 "php_bin": config.php_bin, "run_as_user": config.mautic_run_as_user}, "7.2.4")
            return operation()
        return _run_once(config, record, value, execute)
    return config, installs, value["run_id"], job


def test_owned_upgrade_joins_only_its_lifecycle_commands_and_restores_admission(tmp_path, monkeypatch):
    config, installs, run_id, job = owned_fixture(tmp_path, monkeypatch)
    selected, neighbor = installs
    commands = []
    monkeypatch.setattr(cli, "execute_mautic_command", lambda **kw: (commands.append(kw["command"]) or 0, "ok"))
    def command(root, operation=None, name="version"):
        return cli._run_manual_command_with_scheduler(cfg=config, root=root, command=name,
            instance_id=None, php_bin="/usr/bin/php", timeout_sec=10, run_as_user="www-data", operation_id=operation)
    def operation():
        with admission(config, selected.instance_uid, run_id) as proof:
            from mcd_agent.update_admission import _source_operation_lock_available
            assert _source_operation_lock_available(config) is False
            assert instance_maintenance(config, selected)["active"]
            assert not instance_maintenance(config, neighbor)["active"]
            assert command(selected.root)[1] == "instance_maintenance_admission_blocked"
            assert command(selected.root, "foreign-run")[1] == "instance_maintenance_admission_blocked"
            assert command(neighbor.root, run_id)[1] == "instance_operation_admission_not_owned"
            assert command(selected.root, run_id, "segments:update")[1] == "instance_operation_admission_not_owned"
            assert command(selected.root, run_id) == (0, "ok")
        assert proof["admission_restored"] is True
        assert _source_operation_lock_available(config) is True
        assert command(selected.root, run_id)[1] == "instance_operation_admission_not_owned"
        return {"status": "succeeded", "maintenance": proof}
    result = job(operation)
    assert result["status"] == "succeeded" and commands == ["version"]
    assert job(lambda: pytest.fail("must not replay"))["no_replay"]


def test_metadata_sync_joins_only_exact_upgrade_and_uses_fixed_arguments(tmp_path, monkeypatch):
    config, installs, run_id, job = owned_fixture(tmp_path, monkeypatch)
    selected, neighbor = installs
    command = "doctrine:migrations:sync-metadata-storage"
    events = []
    monkeypatch.setattr(cli, "execute_mautic_command", lambda **kw: (events.append(kw) or 0, "metadata ready"))

    def invoke(root=selected.root, operation_id=run_id, args=None, instance_id=None):
        return cli._run_manual_command_with_scheduler(
            cfg=config, root=root, php_bin="/incorrect", timeout_sec=10,
            run_as_user="incorrect", command=command, instance_id=instance_id,
            console_args=args, operation_id=operation_id)

    assert invoke(operation_id=None, args=["--no-interaction"])[1] == "instance_operation_admission_not_owned"

    def operation():
        with admission(config, selected.instance_uid, run_id):
            assert invoke(neighbor.root, args=["--no-interaction"])[1] == "instance_operation_admission_not_owned"
            for args in ([], ["--no-interaction", "--em=other"], ["--configuration=outside.php"]):
                assert invoke(args=args)[1] == "upgrade_metadata_sync_arguments_invalid"
            assert invoke(args=["--no-interaction"], instance_id=1)[1] == "upgrade_metadata_sync_arguments_invalid"
            assert invoke(args=["--no-interaction"]) == (0, "metadata ready")
        return {"status": "succeeded"}

    assert job(operation)["status"] == "succeeded"
    executed, = events
    assert executed["root"] == selected.root
    assert executed["php_bin"] == config.php_bin and executed["run_as_user"] == config.mautic_run_as_user
    assert executed["console_args"] == ["--no-interaction"]


def test_existing_foreign_maintenance_is_never_claimed_or_cleared(tmp_path, monkeypatch):
    config, installs, run_id, job = owned_fixture(tmp_path, monkeypatch)
    selected = installs[0]
    instance_maintenance(config, selected, action="on", operation_id="operator")
    def operation():
        with pytest.raises(UpgradeAdmissionError, match="already_active"):
            with admission(config, selected.instance_uid, run_id):
                pytest.fail("must not execute")
        return {"status": "failed"}
    job(operation)
    assert instance_maintenance(config, selected)["active"]


def test_upgrade_waits_for_transient_scheduler_shared_admission(tmp_path, monkeypatch):
    import fcntl
    import threading
    from mcd_agent.maintenance_mode import _instance_maintenance_paths
    config, installs, run_id, job = owned_fixture(tmp_path, monkeypatch)
    selected, neighbor = installs
    _, lock = _instance_maintenance_paths(config, selected.root)
    lock.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd, fcntl.LOCK_SH)
    inode = lock.stat().st_ino
    sleeping = threading.Event()
    real_sleep = __import__('time').sleep
    def wait(seconds):
        sleeping.set()
        real_sleep(seconds)
    monkeypatch.setattr('mcd_agent.maintenance_mode.time.sleep', wait)
    def release():
        assert sleeping.wait(2)
        fcntl.flock(fd, fcntl.LOCK_UN)
    worker = threading.Thread(target=release)
    worker.start()
    try:
        def operation():
            with admission(config, selected.instance_uid, run_id) as proof:
                assert sleeping.is_set()
                assert instance_maintenance(config, selected)['active']
                assert not instance_maintenance(config, neighbor)['active']
            assert proof['admission_restored']
            return {'status': 'succeeded'}
        assert job(operation)['status'] == 'succeeded'
        assert lock.stat().st_ino == inode
    finally:
        worker.join(timeout=3)
        os.close(fd)


def test_waiting_upgrade_cannot_take_owner_created_during_status_race(tmp_path, monkeypatch):
    from mcd_agent import maintenance_mode as maintenance
    config, installs, run_id, job = owned_fixture(tmp_path, monkeypatch)
    selected = installs[0]
    original = maintenance.instance_maintenance
    def raced(*args, **kwargs):
        result = original(*args, **kwargs)
        if kwargs.get('action') == 'status':
            original(config, selected, action='on', operation_id='operator-race')
        return result
    monkeypatch.setattr(maintenance, 'instance_maintenance', raced)
    def operation():
        with pytest.raises(UpgradeAdmissionError, match='already_owned'):
            with admission(config, selected.instance_uid, run_id):
                pytest.fail('must not execute')
        return {'status': 'failed'}
    job(operation)
    state = maintenance._read_instance_maintenance(config, selected.root)
    assert state['active'] and state['operation_id'] == 'operator-race'


def test_exclusive_wait_timeout_preserves_shared_holder(tmp_path):
    import fcntl
    from types import SimpleNamespace
    from mcd_agent.maintenance_mode import instance_dispatch_fence, InstanceMaintenanceError
    config = SimpleNamespace(scheduler_pause_flag_path=str(tmp_path/'pause'))
    root = str(tmp_path/'instance')
    with instance_dispatch_fence(config, root) as admitted:
        assert admitted
        with pytest.raises(InstanceMaintenanceError, match='admission_busy'):
            with instance_dispatch_fence(config, root, exclusive=True, exclusive_wait_sec=0.05):
                pytest.fail('must not acquire')
        # A timed-out waiter neither unlocked nor deleted the existing inode.
        from mcd_agent.maintenance_mode import _instance_maintenance_paths
        _, path = _instance_maintenance_paths(config, root)
        fd = os.open(path, os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)


def test_busy_instance_fails_before_algorithm_and_restores_only_owned_fence(tmp_path, monkeypatch):
    config, installs, run_id, job = owned_fixture(tmp_path, monkeypatch)
    selected = installs[0]
    monkeypatch.setattr("mcd_agent.mautic_upgrade_runtime._INSTANCE_DRAIN_TIMEOUT_SEC", 0)
    monkeypatch.setattr("mcd_agent.maintenance_mode.focused_running_observation", lambda *a: {
        "running_tasks": {"tracked": 1, "external": 0, "sql": 0},
        "running_observation_complete": True, "drained": False, "observation_error": ""})
    def operation():
        with pytest.raises(UpgradeAdmissionError, match="not_drained") as failure:
            with admission(config, selected.instance_uid, run_id):
                pytest.fail("must not execute")
        assert failure.value.evidence["admission_restored"] is True
        assert failure.value.evidence["drain_timed_out"] is True
        return {"status": "failed"}
    job(operation)
    assert not instance_maintenance(config, selected)["active"]


def test_upgrade_waits_for_existing_task_to_finish_without_reopening_admission(tmp_path, monkeypatch):
    config, installs, run_id, job = owned_fixture(tmp_path, monkeypatch)
    selected, neighbor = installs
    observations, sleeps = [], []
    def observe(*_args):
        assert instance_maintenance(config, selected)["active"]
        assert not instance_maintenance(config, neighbor)["active"]
        tracked = 1 if not observations else 0
        observations.append(tracked)
        return {"running_tasks": {"tracked": tracked, "external": 0, "sql": 0},
                "running_observation_complete": True, "drained": tracked == 0, "observation_error": ""}
    monkeypatch.setattr("mcd_agent.maintenance_mode.focused_running_observation", observe)
    monkeypatch.setattr("mcd_agent.mautic_upgrade_runtime.time.sleep", sleeps.append)
    def operation():
        with admission(config, selected.instance_uid, run_id) as proof:
            assert observations == [1, 0] and sleeps == [0.2]
            assert proof["drained"] and proof["drain_attempts"] == 2
            assert not proof["drain_timed_out"]
        assert proof["admission_restored"]
        return {"status": "succeeded"}
    assert job(operation)["status"] == "succeeded"


def test_unknown_running_observation_fails_without_waiting_or_running_algorithm(tmp_path, monkeypatch):
    config, installs, run_id, job = owned_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr("mcd_agent.maintenance_mode.focused_running_observation", lambda *_args: {
        "running_tasks": {"tracked": None, "external": None, "sql": None},
        "running_observation_complete": False, "drained": False, "observation_error": "fixture_unknown"})
    monkeypatch.setattr("mcd_agent.mautic_upgrade_runtime.time.sleep", lambda *_args: pytest.fail("unknown must fail closed"))
    def operation():
        with pytest.raises(UpgradeAdmissionError, match="not_drained") as failure:
            with admission(config, installs[0].instance_uid, run_id):
                pytest.fail("algorithm must not run")
        assert failure.value.evidence["admission_restored"]
        assert failure.value.evidence["observation_error"] == "fixture_unknown"
        return {"status": "failed"}
    job(operation)


def test_drain_deadline_is_bounded_and_preserves_live_work(tmp_path, monkeypatch):
    config, installs, run_id, job = owned_fixture(tmp_path, monkeypatch)
    clock, sleeps = [0.0], []
    monkeypatch.setattr("mcd_agent.mautic_upgrade_runtime._INSTANCE_DRAIN_TIMEOUT_SEC", 0.3)
    monkeypatch.setattr("mcd_agent.mautic_upgrade_runtime.time.monotonic", lambda: clock[0])
    def sleep(seconds):
        sleeps.append(seconds)
        clock[0] += seconds
    monkeypatch.setattr("mcd_agent.mautic_upgrade_runtime.time.sleep", sleep)
    monkeypatch.setattr("mcd_agent.maintenance_mode.focused_running_observation", lambda *_args: {
        "running_tasks": {"tracked": 1, "external": 0, "sql": 0},
        "running_observation_complete": True, "drained": False, "observation_error": ""})
    def operation():
        with pytest.raises(UpgradeAdmissionError, match="not_drained") as failure:
            with admission(config, installs[0].instance_uid, run_id):
                pytest.fail("must not bypass live work")
        assert sum(sleeps) == pytest.approx(0.3)
        assert failure.value.evidence["drain_attempts"] == 3
        assert failure.value.evidence["drain_timed_out"]
        assert failure.value.evidence["running_tasks"]["tracked"] == 1
        assert failure.value.evidence["admission_restored"]
        return {"status": "failed"}
    job(operation)


def test_operator_owner_change_during_drain_is_not_cleared(tmp_path, monkeypatch):
    config, installs, run_id, job = owned_fixture(tmp_path, monkeypatch)
    selected = installs[0]
    monkeypatch.setattr("mcd_agent.maintenance_mode.focused_running_observation", lambda *_args: {
        "running_tasks": {"tracked": 1, "external": 0, "sql": 0},
        "running_observation_complete": True, "drained": False, "observation_error": ""})
    def operator_change(_seconds):
        instance_maintenance(config, selected, action="off")
        instance_maintenance(config, selected, action="on", operation_id="operator")
    monkeypatch.setattr("mcd_agent.mautic_upgrade_runtime.time.sleep", operator_change)
    def operation():
        with pytest.raises(UpgradeAdmissionError, match="not_owned"):
            with admission(config, selected.instance_uid, run_id):
                pytest.fail("must not run after ownership change")
        from mcd_agent.maintenance_mode import _read_instance_maintenance
        state = _read_instance_maintenance(config, selected.root)
        assert state["active"] and state["operation_id"] == "operator"
        return {"status": "failed"}
    job(operation)


def test_operator_change_during_operation_is_preserved_and_reported(tmp_path, monkeypatch):
    config, installs, run_id, job = owned_fixture(tmp_path, monkeypatch)
    selected = installs[0]
    def operation():
        with admission(config, selected.instance_uid, run_id) as proof:
            instance_maintenance(config, selected, action="off")
            instance_maintenance(config, selected, action="on", operation_id="operator")
        assert proof["admission_restored"] is False
        assert instance_maintenance(config, selected)["active"]
        return {"status": "succeeded"}
    job(operation)


def test_internal_apply_all_uses_bound_target_inside_owned_upgrade(tmp_path, monkeypatch):
    config, installs, run_id, job = owned_fixture(tmp_path, monkeypatch)
    selected = installs[0]
    source = Path(selected.root) / "docroot/app/fixture.txt"
    source.parent.mkdir(parents=True)
    source.write_text("before\n")
    monkeypatch.setattr("mcd_agent.plugins._fetch_json", lambda *a, **k: catalog_fixture())
    from mcd_agent.mautic_patch_operation import run
    def operation():
        with admission(config, selected.instance_uid, run_id):
            result = run(config, instance_uid=selected.instance_uid, run_id=run_id, target_version="7.2.4",
                phase="before_plugin_reload", reconcile=False)
            assert result["status"] == "success", result
            assert result["target_version"] == "7.2.4" and result["source_version"] == "7.2.3"
        return {"status": "succeeded"}
    job(operation)
    assert source.read_text() == "after\n"


def test_reused_or_unknown_executor_identity_cannot_join_a_saved_run(tmp_path, monkeypatch):
    config, installs, run_id, job = owned_fixture(tmp_path, monkeypatch)
    def operation():
        monkeypatch.setattr("mcd_agent.update_admission._pid_start_time", lambda pid: 9876)
        with pytest.raises(UpgradeAdmissionError, match="intent_not_active"):
            with admission(config, installs[0].instance_uid, run_id):
                pytest.fail("must not execute")
        assert owns_admission(config, installs[0].root, run_id) is False
        assert instance_maintenance(config, installs[0])["active"] is False
        return {"status": "failed"}
    job(operation)


def test_manual_patch_never_mutates_a_fenced_instance(tmp_path, monkeypatch):
    config, installs, _run_id, _job = owned_fixture(tmp_path, monkeypatch)
    selected = installs[0]
    source = Path(selected.root) / "docroot/app/fixture.txt"
    source.parent.mkdir(parents=True)
    source.write_text("before\n")
    instance_maintenance(config, selected, action="on", operation_id="operator")
    monkeypatch.setattr("mcd_agent.plugins._fetch_json", lambda *a, **k: pytest.fail("must block before catalog fetch"))
    from mcd_agent.mautic_patch_operation import run
    result = run(config, instance_uid=selected.instance_uid, run_id="manual-fixture", reconcile=False)
    assert result["status"] == "error"
    assert result["reason"] == "instance_maintenance_admission_blocked"
    assert source.read_text() == "before\n"
    assert instance_maintenance(config, selected)["active"]


def test_generic_runner_restores_owned_admission_on_execution_error(tmp_path, monkeypatch):
    from mcd_agent import scenario_command_runtime as runtime
    from mcd_agent.commercial_self_hosted import RunnerExecutionError
    config, installs, run_id, job = owned_fixture(tmp_path, monkeypatch)
    selected = installs[0]
    catalog = tmp_path / "catalog.json"
    catalog.write_text(json.dumps({"targets": [{"target_version": "7.2.4", "source_line": "7.2"}]}))
    record = {"rules": {"module": {"id": "mautic-upgrade"},
        "execution": {"operation_id": "command.inputs.run_id"}, "context": {"bindings": {
        "target": "target_resolver.latest_compatible_target", "root": "selected_instance.application_root"}}},
        "catalog_path": str(catalog), "catalog_sha256": hashlib.sha256(catalog.read_bytes()).hexdigest(),
        "scenario_id": "mautic-upgrade", "scenario_revision": "fixture"}
    monkeypatch.setattr(runtime, "provide", lambda *a, **k: {
        "application_root": selected.root, "source_version": "7.2.3", "install_type": "composer"})
    def materialize(_record):
        assert not instance_maintenance(config, selected)["active"]
        stage = tempfile.TemporaryDirectory()
        return stage, {}, Path(stage.name) / "scenario", None, None, None
    monkeypatch.setattr(runtime, "_materialize", materialize)
    def launch(**_kwargs):
        assert owns_admission(config, selected.root, run_id)
        raise RunnerExecutionError("fixture_failed", result={"status": "failed", "error_code": "fixture_failed"})
    monkeypatch.setattr(runtime, "launch", launch)
    result = job(lambda: runtime._execute_record(record,
        {"instance_uid": selected.instance_uid, "run_id": run_id}, {}, config))
    assert result["status"] == "failed"
    assert result["terminal_receipt"]["error_code"] == "fixture_failed"
    assert result["maintenance"]["admission_restored"] is True
    assert not instance_maintenance(config, selected)["active"]


def test_owned_lifecycle_reuses_its_runtime_snapshot_without_cluster_dispatch(tmp_path, monkeypatch):
    config, installs, run_id, job = owned_fixture(tmp_path, monkeypatch)
    original_php = config.php_bin
    calls = []
    monkeypatch.setattr(cli, "cluster_route_for_command", lambda *a: pytest.fail("local lifecycle must not dispatch neighbors"))
    monkeypatch.setattr(cli, "execute_mautic_command", lambda **kwargs: calls.append(kwargs) or (0, "7.2.4"))
    def operation():
        config.php_bin = "/changed-after-operation-admission"
        with admission(config, installs[0].instance_uid, run_id):
            assert cli._run_manual_command_with_scheduler(cfg=config, root=installs[0].root,
                php_bin=config.php_bin, run_as_user="changed-user", command="version", instance_id=None,
                timeout_sec=10, operation_id=run_id) == (0, "7.2.4")
        return {"status": "succeeded"}
    job(operation)
    assert calls[0]["php_bin"] == original_php
    assert calls[0]["run_as_user"] == "www-data"
    assert calls[0]["console_path"] == str(Path(installs[0].root) / "bin/console")
