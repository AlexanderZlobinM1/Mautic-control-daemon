import hashlib
import json
import sqlite3
from pathlib import Path
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from mcd_agent import daemon
from mcd_agent import state_recovery as recovery
from mcd_agent.config import load_config
from mcd_agent.state_db import connect_state_db


@pytest.fixture
def recovery_config_path(request, tmp_path):
    try:
        return Path(request.getfixturevalue("installed_workload_data")["config_path"])
    except pytest.FixtureLookupError:
        # Stable retains its native profile fixture; do not forward-port the
        # 1.7 external workload extraction as part of this shared hotfix.
        path = tmp_path / "mcd.toml"
        path.write_text('[profile]\nname="custom"\n')
        return path


def corrupt(path, kind="header"):
    if kind == "header":
        path.write_bytes(b"corrupt SQLite state\0" * 100)
    else:
        store = daemon.TaskStore(str(path))
        store.put_runtime_sync("old_replay_intent", {"tasks": ["do-not-replay"]})
        store.put_runtime_sync("old_cycle_claims_cursor", {"status": "active", "claimed": [7], "done": [8], "cursor": 9})
        for index, state in enumerate(["running", "done", "lost"]):
            store.conn.execute("INSERT INTO tasks(root,task_key,task_type,command_str,pid,timeout_sec,state,started_at) VALUES(?,?,?,?,?,?,?,?)",
                               ("/old/root", f"old-{index}", "segment", "old-command-never-run", 999999, 60, state, 10.0))
        store.conn.execute("INSERT INTO manual_requests(root,task_type,command_str,timeout_sec,status,requested_at) VALUES(?,?,?,?,?,?)",
                           ("/old/root", "import", "old-request-never-run", 60, "pending", 10.0))
        store.conn.commit()
        store.close()
        conn = sqlite3.connect(path)
        page = conn.execute("SELECT rootpage FROM sqlite_master WHERE name='runtime_sync'").fetchone()[0]
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        conn.close()
        with path.open("r+b") as stream:
            stream.seek((page - 1) * page_size)
            stream.write(b"\xff" * 100)


@pytest.mark.parametrize("kind", ["header", "runtime_page"])
def test_three_failed_checks_quarantine_then_native_empty_schema(tmp_path, kind):
    path = tmp_path / "state.db"
    corrupt(path, kind)
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    native = recovery._check
    checks = []
    def check(p):
        checks.append(Path(p))
        return native(p)
    with patch.object(recovery, "_check", side_effect=check):
        receipt = recovery.prepare_state_database(path, daemon._initialize_recovery_state_schema, sleep=lambda _: None)
    assert checks.count(path) == 3
    assert receipt["attempts"] == 3 and receipt["phase"] == "runtime_sync_pending"
    assert receipt["temporary_state_restored"] is False and receipt["replayed_tasks"] == 0
    evidence = next(row for row in receipt["files"] if row["original_path"] == str(path))
    assert evidence["sha256"] == before
    assert hashlib.sha256(Path(evidence["quarantine_path"]).read_bytes()).hexdigest() == before
    conn = sqlite3.connect(path)
    try:
        for table in ["tasks", "manual_requests", "runtime_sync", "instances", "weight_cache"]:
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
        assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    finally:
        conn.close()
    # Restart never resets a healthy replacement or re-imports quarantine.
    identity = path.stat().st_ino
    again = recovery.prepare_state_database(path, Mock(side_effect=AssertionError("replayed reset")))
    assert again["files"] == receipt["files"] and path.stat().st_ino == identity
    recovery.update_receipt(path, status="recovered", phase="ready")
    assert recovery.prepare_state_database(path, Mock()) is None


def test_wal_shm_are_quarantined_with_hashes(tmp_path):
    path = tmp_path / "state.db"
    corrupt(path)
    for suffix in ["-wal", "-shm"]:
        Path(str(path) + suffix).write_bytes(("forensic" + suffix).encode())
    expected = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in tmp_path.glob('state.db*')}
    receipt = recovery.prepare_state_database(path, daemon._initialize_recovery_state_schema, sleep=lambda _: None)
    assert len(receipt["files"]) == 3
    for row in receipt["files"]:
        # SQLite read-only validation may update SHM read marks. DB/WAL
        # bytes must remain intact; all three hashes bind quarantine bytes.
        if not row["original_path"].endswith("-shm"):
            assert expected[Path(row["original_path"]).name] == row["sha256"]
        assert hashlib.sha256(Path(row["quarantine_path"]).read_bytes()).hexdigest() == row["sha256"]


def test_locked_db_is_never_reset_and_checks_are_bounded(tmp_path):
    path = tmp_path / "state.db"
    daemon.TaskStore(str(path)).close()
    before = path.read_bytes()
    with patch.object(recovery, "_check", side_effect=sqlite3.OperationalError("database is locked")) as check:
        with pytest.raises(recovery.RecoveryDeferred, match="state_database_unavailable"):
            recovery.prepare_state_database(path, Mock(), sleep=lambda _: None)
    assert check.call_count == 3 and path.read_bytes() == before
    assert not list(tmp_path.glob("*.quarantine-*"))


def test_live_store_lease_defers_reset_until_owner_closes(tmp_path):
    path = tmp_path / "state.db"
    # Even a handle which has not started an SQL transaction protects the file.
    live = connect_state_db(path)
    path.write_bytes(b"not a SQLite database")
    try:
        with pytest.raises(recovery.RecoveryDeferred, match="state_database_in_use"):
            recovery.prepare_state_database(path, daemon._initialize_recovery_state_schema, sleep=lambda _: None)
        assert not list(tmp_path.glob("*.quarantine-*"))
    finally:
        live.close()
    assert recovery.prepare_state_database(path, daemon._initialize_recovery_state_schema, sleep=lambda _: None)["status"] == "reset"


def test_failed_open_releases_lease_and_failed_creation_resumes_same_evidence(tmp_path):
    path = tmp_path / "state.db"
    corrupt(path)
    with pytest.raises(sqlite3.DatabaseError):
        connect_state_db(path)
    with pytest.raises(OSError, match="fixture disk failure"):
        recovery.prepare_state_database(path, Mock(side_effect=OSError("fixture disk failure")), sleep=lambda _: None)
    first = recovery.read_receipt(path)
    assert first["phase"] == "creating" and not path.exists()
    second = recovery.prepare_state_database(path, daemon._initialize_recovery_state_schema)
    assert second["files"] == first["files"]
    assert len(list(tmp_path.glob("*.quarantine-*"))) == 1


def test_corrupt_receipt_paths_cannot_mutate_another_file(tmp_path):
    path = tmp_path / "state.db"
    corrupt(path)
    victim = tmp_path / "import.csv"
    victim.write_bytes(b"must remain unchanged")
    receipt = {"schema": recovery.SCHEMA, "database_path": str(path), "phase": "quarantining",
               "files": [{"original_path": str(victim), "quarantine_path": str(tmp_path / "victim"), "sha256": "0" * 64}]}
    recovery.receipt_path(path).write_text(json.dumps(receipt))
    with pytest.raises(recovery.RecoveryDeferred, match="state_recovery_receipt_invalid"):
        recovery.prepare_state_database(path, Mock())
    assert victim.read_bytes() == b"must remain unchanged"


def test_unavailable_recovery_waits_in_same_process_not_restart_loop(tmp_path):
    waits = []
    stop = SimpleNamespace(is_set=lambda: len(waits) >= 2, wait=lambda interval: waits.append(interval))
    with patch.object(recovery, "prepare_state_database", side_effect=recovery.RecoveryDeferred("state_database_in_use", attempts=3)) as prepare:
        with pytest.raises(recovery.RecoveryDeferred, match="state_recovery_stopped"):
            recovery.wait_for_state_database(tmp_path / "state.db", Mock(), stop_event=stop)
    assert prepare.call_count == 2 and waits == [60.0, 60.0]


def test_reset_sync_fills_only_missing_or_invalid_runtime_and_preserves_local(recovery_config_path, tmp_path):
    config_path = recovery_config_path
    state_path = tmp_path / "state.db"
    config_path.write_text(config_path.read_text() + f'''\n[runtime]\nstate_db_path="{state_path}"\nscheduler_host_max_parallel=0\nsegment_lazy_update_enabled=false\ncampaign_whitelist=[]\nsegment_regular_parallel_idle=""\n''')
    cfg = load_config(str(config_path), allow_recover_from_mcc=False)
    corrupt(state_path)
    recovery.prepare_state_database(state_path, daemon._initialize_recovery_state_schema, sleep=lambda _: None)
    store = daemon.TaskStore(str(state_path))
    response = {"status": "ok", "desired_state": {"revision": 1, "updated_at": 10.0}, "runtime_overrides": {"scheduler_host_max_parallel": 9,
                "segment_lazy_update_enabled": True, "campaign_whitelist": [17],
                "segment_regular_parallel_idle": 3, "campaign_limit": 1234}}
    with patch.object(daemon, "fetch_runtime_overrides", return_value=response):
        cfg = replace(cfg, mcc_url="https://mcc.fixture", mcc_token="fixture", mcc_host_name="fixture-host")
        assert daemon._bootstrap_reset_runtime_before_admission(cfg, store, ["fixture-uid"], single_cycle=True) == "applied"
    after = load_config(str(config_path), allow_recover_from_mcc=False)
    assert after.scheduler_host_max_parallel == 0
    assert after.segment_lazy_update_enabled is False
    assert after.campaign_whitelist == []
    assert after.segment_regular_parallel_idle == 3 and after.campaign_limit == 1234
    assert store.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
    assert store.conn.execute("SELECT COUNT(*) FROM manual_requests").fetchone()[0] == 0
    assert store.get_runtime_sync("old_replay_intent") is None
    assert store.get_runtime_sync("local_runtime")["scheduler_host_max_parallel"] == 0
    assert recovery.read_receipt(state_path)["runtime_keys_filled"] == ["campaign_limit", "segment_regular_parallel_idle"]
    store.close()


def test_missing_desired_state_retries_three_times_then_waits_without_admission(tmp_path):
    path = tmp_path / "state.db"
    corrupt(path)
    recovery.prepare_state_database(path, daemon._initialize_recovery_state_schema, sleep=lambda _: None)
    waits = []
    stop = SimpleNamespace(is_set=lambda: 60.0 in waits, wait=lambda interval: waits.append(interval) or False)
    with patch.object(daemon, "_bootstrap_remote_runtime_before_local_baseline", return_value="error") as fetch:
        with pytest.raises(recovery.RecoveryDeferred, match="state_recovery_stopped"):
            daemon._bootstrap_reset_runtime_before_admission(SimpleNamespace(state_db_path=str(path)), Mock(), [], stop_event=stop)
    assert fetch.call_count == 3 and waits == [0.1, 0.2, 60.0]
    assert recovery.read_receipt(path)["phase"] == "runtime_sync_pending"


def test_non_sqlite_backend_does_not_restore_hybrid_tasks_or_reset_files(tmp_path):
    path = tmp_path / "state.db"
    corrupt(path)
    before = path.read_bytes()
    with pytest.raises(recovery.RecoveryDeferred, match="state_recovery_backend_not_sqlite"):
        recovery.prepare_state_database(path, Mock(), sleep=lambda _: None, allow_reset=False)
    assert path.read_bytes() == before and not list(tmp_path.glob("*.quarantine-*"))


def test_partial_instance_rows_fill_fields_without_duplicate_alias_or_empty_clear():
    current = {"segment_priority_instance_settings": {"site@host": {"enabled": False}},
               "campaign_super_priority_instance_settings": {}}
    remote = {"segment_priority_instance_settings": {"site": {"enabled": True, "segments": [2]}},
              "campaign_super_priority_instance_settings": {"site": {"segments": [8]}}}
    result = daemon._state_reset_fill_missing(current, remote)
    assert result["segment_priority_instance_settings"] == {"site@host": {"enabled": False, "segments": [2]}}
    assert result["campaign_super_priority_instance_settings"] == {}
    assert current["segment_priority_instance_settings"]["site@host"] == {"enabled": False}


@pytest.mark.skipif(__import__('sys').platform != 'linux', reason='requires Linux /proc process adoption')
@pytest.mark.parametrize('owned', [False, True])
def test_linux_reset_preserves_live_import_adopts_once_and_resumes_queue(tmp_path, recovery_config_path, owned):
    import os
    import subprocess
    import sys
    import time
    from collections import deque

    root = tmp_path / 'mautic'
    (root / 'bin').mkdir(parents=True)
    csv = root / 'import.csv'
    csv.write_bytes(b'email\nfixture@example.invalid\n')
    app_db = root / 'application-db-sentinel'
    app_db.write_bytes(b'Mautic DB must remain untouched')
    console = root / 'bin/console'
    console.write_text('''import pathlib,sys,time
root=pathlib.Path(__file__).parent.parent
n=0
while not (root/'release').exists():
 n+=1
 (root/'progress').write_text(str(n))
 time.sleep(0.02)
''')
    environment = {k: v for k, v in os.environ.items() if not k.startswith('MCD_TASK_')}
    if owned:
        environment.update(MCD_TASK_OWNER='mcd', MCD_TASK_ROOT=str(root), MCD_TASK_TYPE='import',
                           MCD_TASK_KEY=daemon._task_key(str(root), 'import', None), MCD_TASK_TIMEOUT_SEC='0')
    child = subprocess.Popen([sys.executable, str(console), 'mautic:import'], env=environment,
                             start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    store = None
    try:
        deadline = time.monotonic() + 3
        while not (root / 'progress').exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert child.poll() is None and (root / 'progress').exists()
        first_progress = int((root / 'progress').read_text())
        path = tmp_path / 'state.db'
        corrupt(path, 'runtime_page')
        receipt = recovery.prepare_state_database(path, daemon._initialize_recovery_state_schema, sleep=lambda _: None)
        assert child.poll() is None
        cfg_path = recovery_config_path
        cfg_path.write_text(cfg_path.read_text() + f'\n[runtime]\nstate_db_path="{path}"\nscheduler_host_max_parallel=0\nsegment_lazy_update_enabled=false\n')
        cfg = replace(load_config(str(cfg_path), allow_recover_from_mcc=False),
                      mcc_url='https://mcc.fixture', mcc_token='fixture', mcc_host_name='fixture-host')
        store = daemon.TaskStore(str(path))
        response = {'status': 'ok', 'desired_state': {'revision': 1, 'updated_at': 10.0},
                    'runtime_overrides': {'segment_regular_parallel_idle': 2}}
        running = {}
        installs = [SimpleNamespace(root=str(root), instance_uid='fixture-uid')]
        adoption = daemon._sync_external_running_tasks_unfenced(installs=installs, running=running, popens={}, store=store)
        assert adoption['adopted'] == 1 and len(running) == 1
        task = next(iter(running.values()))
        assert task.external is (not owned) and task.pid == child.pid and task.task_type == 'import'
        assert daemon._external_task_identity_evidence(task)['task_identity_match']
        with patch.object(daemon, 'fetch_runtime_overrides', return_value=response):
            assert daemon._bootstrap_reset_runtime_before_admission(cfg, store, ['fixture-uid'], single_cycle=True) == 'applied'
        cfg = load_config(str(cfg_path), allow_recover_from_mcc=False)
        assert cfg.segment_regular_parallel_idle == 2 and cfg.segment_lazy_update_enabled is False
        with patch.object(daemon, '_kill_pid') as kill:
            daemon._monitor_running(config=cfg, store=store, running=running, popens={},
                                    import_liveness_probe=lambda _: {'file_progress': (root/'progress').read_text()})
            kill.assert_not_called()
        assert child.poll() is None
        assert daemon._sync_external_running_tasks_unfenced(installs=installs, running=running, popens={}, store=store)['adopted'] == 0
        observation = store.conn.execute("SELECT payload_json FROM runtime_sync WHERE key LIKE 'external_task_observation:%'").fetchall()
        assert len(observation) == (0 if owned else 1)
        if observation:
            assert json.loads(observation[0][0])['executable_intent'] is False
        # A daemon restart re-observes the real live process, never replays a row.
        store.close()
        store = daemon.TaskStore(str(path))
        running = daemon._load_orphans_from_store(store)
        assert daemon._sync_external_running_tasks_unfenced(installs=installs, running=running, popens={}, store=store)['adopted'] == (0 if owned else 1)
        assert len(running) == 1 and next(iter(running.values())).pid == child.pid
        assert store.conn.execute('SELECT COUNT(*) FROM tasks').fetchone()[0] == (1 if owned else 0)
        ring = deque([200])
        fill = dict(ring=ring, ring_limit=1, total_limit=1, root=str(root), task_type='import',
                    running=running, ring_entities=None, config=cfg, store=store, popens={},
                    build_args=lambda _: [sys.executable, str(console), 'mautic:import'])
        with patch.object(daemon, '_submit_if_slot') as submit:
            assert daemon._fill_from_ring(**fill) == 0
            submit.assert_not_called()
        time.sleep(0.1)
        assert int((root/'progress').read_text()) > first_progress
        (root/'release').touch()
        assert child.wait(timeout=3) == 0
        if owned:
            daemon._monitor_running(config=cfg, store=store, running=running, popens={},
                                    import_liveness_probe=lambda _: {'completed': True})
        assert daemon._sync_external_running_tasks_unfenced(installs=installs, running=running, popens={}, store=store)['released'] == (0 if owned else 1)
        assert not running
        # Execute the next newly admitted item through the native MCD
        # submit/supervision path, rather than only asserting an enqueue.
        assert daemon._fill_from_ring(**fill) == 1
        assert len(running) == 1
        next_task = next(iter(running.values()))
        assert next_task.pid != child.pid and next_task.entity_id == 200
        assert next_task.row_id > 0
        next_process = fill['popens'][next_task.task_key]
        assert next_process.wait(timeout=3) == 0
        daemon._monitor_running(config=cfg, store=store, running=running, popens=fill['popens'])
        terminal = store.conn.execute('SELECT state,rc FROM tasks WHERE id=?', (next_task.row_id,)).fetchone()
        assert tuple(terminal) == ('done', 0)
        assert not running
        assert csv.read_bytes() == b'email\nfixture@example.invalid\n'
        assert app_db.read_bytes() == b'Mautic DB must remain untouched'
        print(json.dumps({'scenario': 'malformed SQLite + missing runtime + live mautic:import',
                          'checks': receipt['attempts'], 'mcd_owned': owned, 'old_tasks_replayed': 0,
                          'live_import_re_adopted': True, 'duplicate_launches': 0,
                          'import_exit_code': child.returncode, 'next_queue_item_started': True, 'next_queue_item_rc': 0}))
    finally:
        if store is not None:
            store.close()
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=3)


def test_fresh_external_tracking_updates_reused_pid_identity_without_replay(tmp_path):
    store = daemon.TaskStore(str(tmp_path/'state.db'))
    row = dict(root='/fixture/root', task_type='import', entity_id=None, pid=12345,
               started_at=100, command_str='php|/fixture/root/bin/console|mautic:import',
               pid_start_time=10, process_group_id=12345, session_id=12345)
    running = {}
    with patch.object(daemon, 'list_external_runtime_task_summaries', return_value=[row]):
        assert daemon._sync_external_running_tasks_unfenced(installs=[], running=running, popens={}, store=store)['adopted'] == 1
    row = {**row, 'pid_start_time': 20}
    with patch.object(daemon, 'list_external_runtime_task_summaries', return_value=[row]):
        assert daemon._sync_external_running_tasks_unfenced(installs=[], running=running, popens={}, store=store)['updated'] == 1
    assert len(running) == 1 and next(iter(running.values())).pid_start_time == 20
    observations = [json.loads(row[0]) for row in store.conn.execute("SELECT payload_json FROM runtime_sync WHERE key LIKE 'external_task_observation:%'")]
    assert sorted(row['status'] for row in observations) == ['observed', 'released']
    assert all(row['executable_intent'] is False for row in observations)
    store.close()


def test_health_distinguishes_runtime_recovery_pending_from_ready(recovery_config_path, tmp_path, capsys, monkeypatch):
    import sys
    from mcd_agent import cli
    path = tmp_path / 'state.db'
    corrupt(path)
    recovery.prepare_state_database(path, daemon._initialize_recovery_state_schema, sleep=lambda _: None)
    recovery_config_path.write_text(recovery_config_path.read_text() + f'\n[runtime]\nstate_db_path="{path}"\n')
    monkeypatch.setattr(sys, 'argv', ['mcd-cli','health','--config',str(recovery_config_path),'--json'])
    with patch.object(cli, 'check_runtime_integrity', return_value={'status':'ok'}):
        assert cli.main() == 1
        payload = json.loads(capsys.readouterr().out)
        assert payload['reason'] == 'state_db_recovery_pending'
        recovery.update_receipt(path, status='recovered', phase='ready')
        assert cli.main() == 0
        assert json.loads(capsys.readouterr().out)['status'] == 'ok'


def test_reset_sync_refreshes_mcc_derived_catalog_before_accepting_digest(recovery_config_path, tmp_path):
    path = tmp_path / 'state.db'
    old = {'schema': 'mcd-patch-inventory-catalog-v1', 'revision': 1, 'sha256': '1'*64, 'patches': []}
    new = {**old, 'revision': 2, 'sha256': '2'*64}
    from mcd_agent.config import _toml_literal
    recovery_config_path.write_text(recovery_config_path.read_text() +
        f'\n[runtime]\nstate_db_path="{path}"\npatch_inventory_catalog={_toml_literal(old)}\nscheduler_host_max_parallel=0\n')
    cfg = replace(load_config(str(recovery_config_path), allow_recover_from_mcc=False),
                  mcc_url='https://mcc.fixture', mcc_token='fixture', mcc_host_name='fixture-host')
    corrupt(path)
    recovery.prepare_state_database(path, daemon._initialize_recovery_state_schema, sleep=lambda _:None)
    store = daemon.TaskStore(str(path))
    response = {'status':'ok','desired_state':{'revision':1,'updated_at':10.0},
                'runtime_overrides':{'patch_inventory_catalog':new,'scheduler_host_max_parallel':8},
                'derived_runtime_sha256':{'patch_inventory_catalog':'2'*64}}
    with patch.object(daemon,'fetch_runtime_overrides',return_value=response):
        assert daemon._bootstrap_reset_runtime_before_admission(cfg,store,[],single_cycle=True) == 'applied'
    loaded = load_config(str(recovery_config_path),allow_recover_from_mcc=False)
    assert loaded.patch_inventory_catalog == new and loaded.scheduler_host_max_parallel == 0
    assert store.get_runtime_sync('local_runtime')['patch_inventory_catalog'] == new
    assert recovery.read_receipt(path)['derived_keys_refreshed'] == ['patch_inventory_catalog']
    store.close()


def test_later_corruption_keeps_each_incident_forensic_manifest(tmp_path):
    path = tmp_path/'state.db'
    corrupt(path)
    first = recovery.prepare_state_database(path, daemon._initialize_recovery_state_schema, sleep=lambda _:None)
    directory = Path(first['files'][0]['quarantine_path']).parent
    manifest = directory/'recovery-evidence.json'
    original_evidence = manifest.read_bytes()
    recovery.update_receipt(path,status='recovered',phase='ready',desired_state_received=True,fresh_inventory=True)
    corrupt(path)
    second = recovery.prepare_state_database(path, daemon._initialize_recovery_state_schema, sleep=lambda _:None)
    assert second['files'][0]['quarantine_path'] != first['files'][0]['quarantine_path']
    assert manifest.read_bytes() == original_evidence
    for row in json.loads(original_evidence)['files']:
        assert hashlib.sha256(Path(row['quarantine_path']).read_bytes()).hexdigest() == row['sha256']


def test_quarantine_directory_is_durable_before_fresh_creation_phase(tmp_path):
    import os
    path = tmp_path/'state.db'
    corrupt(path)
    native_sync = os.fsync
    native_update = recovery.update_receipt
    committed = []
    def sync(fd):
        info = os.fstat(fd)
        for directory in tmp_path.glob('*.quarantine-*'):
            if (directory/'state.db').exists():
                target = directory.stat()
                if (target.st_dev,target.st_ino) == (info.st_dev,info.st_ino):
                    committed.append(True)
        native_sync(fd)
    def update(db, **fields):
        if fields.get('phase') == 'creating':
            assert committed, 'quarantined names must be fsynced before creation is committed'
        return native_update(db, **fields)
    with patch.object(recovery.os,'fsync',side_effect=sync), patch.object(recovery,'update_receipt',side_effect=update):
        recovery.prepare_state_database(path,daemon._initialize_recovery_state_schema,sleep=lambda _:None)
    assert committed


def test_access_lease_uses_the_same_lock_for_canonical_path_and_alias(tmp_path):
    from mcd_agent.state_db import state_db_access_lease
    path = tmp_path/'state.db'
    path.write_bytes(b'fixture')
    alias = tmp_path/'other-name.db'
    alias.symlink_to(path)
    reader = state_db_access_lease(path)
    try:
        with pytest.raises(BlockingIOError):
            state_db_access_lease(alias, exclusive=True, blocking=False)
    finally:
        reader.close()
    writer = state_db_access_lease(alias, exclusive=True, blocking=False)
    writer.close()


def test_recovery_config_writer_validates_before_atomic_replace(tmp_path):
    from mcd_agent.config import persist_recovery_runtime_values
    path = tmp_path/'mcd.toml'
    original = '[runtime]\nsegment_priority = [\n  1,\n  2\n]\nsegment_lazy_update_enabled = false\n'
    path.write_text(original)
    persist_recovery_runtime_values(str(path), {'campaign_limit': 1234})
    valid = path.read_bytes()
    assert b'segment_lazy_update_enabled = false' in valid
    # A formatter failure must leave the complete previous valid file intact.
    with pytest.raises(ValueError):
        persist_recovery_runtime_values(str(path), {'segment_priority': [3]})
    assert path.read_bytes() == valid


def test_python310_without_sqlite_error_constants_still_classifies_safely(monkeypatch):
    monkeypatch.delattr(sqlite3, 'SQLITE_CORRUPT', raising=False)
    monkeypatch.delattr(sqlite3, 'SQLITE_NOTADB', raising=False)
    assert recovery._corruption(sqlite3.DatabaseError('database disk image is malformed'))
    assert recovery._corruption(sqlite3.DatabaseError('file is not a database'))
    assert not recovery._corruption(sqlite3.OperationalError('database is locked'))
    assert not recovery._corruption(sqlite3.OperationalError('disk I/O error'))
