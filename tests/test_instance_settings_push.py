from hashlib import sha256
import json
import os
import pwd
from threading import Event
from time import monotonic
from types import SimpleNamespace

import pytest

from mcd_agent import api, instance_settings_push as settings, state_push


class Store:
    def __init__(self):
        self.data = {}

    def get_runtime_sync(self, key):
        return self.data.get(key)

    def put_runtime_sync(self, key, value):
        self.data[key] = value


def make_master(snapshot):
    return {"schema": settings.SCHEMA, "mode": "master", "snapshot": snapshot,
            "sha256": sha256(snapshot.encode()).hexdigest()}


def replace_snapshot(directory, value, user):
    temp = directory / ".save.tmp"
    temp.write_bytes(json.dumps(value, ensure_ascii=False).encode())
    if os.geteuid() == 0:
        os.chown(temp, user.pw_uid, user.pw_gid)
    temp.chmod(0o600)
    temp.replace(directory / settings.FILENAME)


@pytest.fixture
def fixture(tmp_path):
    project = (tmp_path / "project").resolve()
    for subdir in ("bin", "docroot/app", "docroot/plugins"):
        (project / subdir).mkdir(parents=True)
    (project / "bin/console").touch()
    state = tmp_path / "mcd/instance-settings"
    user = pwd.getpwuid(os.geteuid()) if os.geteuid() else pwd.getpwnam("nobody")
    cfg = SimpleNamespace(mautic_run_as_user=user.pw_name, state_db_path=str(tmp_path / "state.db"))
    payload = {"instances": [{"instance_uid": "demo.example", "root": str(project / "docroot"),
                               "runtime": "host", "plugins": [{"bundle": settings.BUNDLE}],
                               "plugin_inventory": {"status": "ok"}}]}
    registration = {"registration_id": "registration", "host_uid": "host", "agent_id": "agent",
                    "generation": 2, "sequence": 12}
    source = settings.InstanceSettingsPush(state)
    try:
        yield source, state / sha256(str(project).encode()).hexdigest(), cfg, payload, registration, user
    finally:
        source.watch.close()


def test_snapshot_enrichment_waits_for_exact_ack_and_remembers_it(fixture, monkeypatch):
    source, directory, cfg, payload, registration, user = fixture
    store = Store()
    state_pusher = state_push.MCCStatePusher(cfg, runtime_store=store)
    monkeypatch.setattr(api, "registration_for_state", lambda *_a, **_kw: registration)
    monkeypatch.setattr(state_push, "mark_state_snapshot_push_result_mysql", lambda *_a, **_kw: None)
    monkeypatch.setattr(state_push, "_ack_plugin_inventory_sync", lambda *_a: None)

    assert source.prepare(cfg, payload, registration, store, {}) is payload
    assert directory.stat().st_uid == user.pw_uid
    assert directory.stat().st_mode & 0o777 == 0o700
    snapshot = make_master('{"roles":[{"name":"редактор"}]}')
    replace_snapshot(directory, snapshot, user)
    sent = []
    ack = {"instance_uid": "demo.example", "type": settings.KIND,
           "mode": "master", "sha256": snapshot["sha256"]}
    def post(binding, path, body, *, timeout, read_result):
        assert binding is registration and read_result and path == "/api/v1/agent/state"
        sent.append(body)
        response_sequence = registration["sequence"] - (len(sent) == 1)
        return True, "http_200", {"sequence": response_sequence, "settings_snapshot_acks": [ack]}

    monkeypatch.setattr(api, "_post_registration", post)
    assert state_pusher.send(payload, settings_push=source) == (True, "http_200")
    assert source.pending and settings.ACK_KEY not in store.data
    assert state_pusher.send(payload, settings_push=source) == (True, "http_200")
    assert not source.pending
    assert sent[0] == sent[1]
    assert sent[1]["instances"][0]["settings_snapshots"] == {settings.KIND: snapshot}
    assert "settings_snapshots" not in payload["instances"][0]
    assert snapshot["snapshot"] not in json.dumps(store.data, ensure_ascii=False)
    def ordinary_post(_binding, path, body, *, timeout):
        assert path == "/api/v1/agent/state" and "settings_snapshots" not in body["instances"][0]
        return True, "http_200"

    monkeypatch.setattr(api, "post_registration_message", ordinary_post)
    assert state_pusher.send(payload, settings_push=source) == (True, "http_200")
    assert len(sent) == 2

    restarted = settings.InstanceSettingsPush(source.root)
    try:
        assert restarted.prepare(cfg, payload, registration, store, {}) is payload
        assert restarted.prepare(cfg, payload, {**registration, "generation": 3}, store, {})["instances"][0][
            "settings_snapshots"] == {settings.KIND: snapshot}
    finally:
        restarted.watch.close()

    disabled = {"schema": settings.SCHEMA, "mode": "receiver", "snapshot": None, "sha256": None}
    replace_snapshot(directory, disabled, user)
    assert source.prepare(cfg, payload, registration, store, {})["instances"][0]["settings_snapshots"] == {
        settings.KIND: disabled,
    }


def test_missing_file_discovers_receiver_through_existing_state_and_deduplicates(fixture, monkeypatch):
    source, directory, cfg, payload, registration, user = fixture
    store = Store()
    state_pusher = state_push.MCCStatePusher(cfg, runtime_store=store)
    monkeypatch.setattr(api, "registration_for_state", lambda *_a, **_kw: registration)
    monkeypatch.setattr(state_push, "mark_state_snapshot_push_result_mysql", lambda *_a, **_kw: None)
    monkeypatch.setattr(state_push, "_ack_plugin_inventory_sync", lambda *_a: None)
    probes = []
    sent = []

    def console(config, uid, root, **kwargs):
        assert config is cfg and (uid, root) == ("demo.example", payload["instances"][0]["root"])
        assert kwargs["command"] == "advanced-permissions:central-sync" and kwargs["timeout_sec"] == 5

        def describe(body):
            assert directory.is_dir() and not (directory / settings.FILENAME).exists()
            assert body == {"schema": "advanced-permissions-local-sync-v1", "action": "describe"}
            probes.append(uid)
            return {"status": "ok", "mode": "receiver", "sha256": "private", "binding_sha256": "private"}

        return describe

    def post(_binding, path, body, *, timeout, read_result):
        assert path == "/api/v1/agent/state" and read_result
        sent.append(body["instances"][0]["settings_snapshots"][settings.KIND])
        report = sent[-1]
        ack = {"instance_uid": "demo.example", "type": settings.KIND,
               "mode": report["mode"], "sha256": report["sha256"]}
        return True, "http_200", {"sequence": registration["sequence"], "settings_snapshot_acks": [ack] if len(sent) > 1 else []}

    def ordinary_post(_binding, path, body, *, timeout):
        assert path == "/api/v1/agent/state" and "settings_snapshots" not in body["instances"][0]
        return True, "http_200"

    monkeypatch.setattr(settings, "plugin_console_client", console)
    monkeypatch.setattr(api, "_post_registration", post)
    monkeypatch.setattr(api, "post_registration_message", ordinary_post)
    assert state_pusher.send(payload, settings_push=source) == (True, "http_200") and source.pending
    assert state_pusher.send(payload, settings_push=source) == (True, "http_200") and not source.pending
    assert state_pusher.send(payload, settings_push=source) == (True, "http_200")
    assert probes == ["demo.example"]
    receiver = {"schema": settings.SCHEMA, "mode": "receiver", "sha256": None, "snapshot": None}
    assert sent == [receiver, receiver]
    assert not (directory / settings.FILENAME).exists()
    master = make_master('{"roles":[]}')
    replace_snapshot(directory, master, user)
    assert state_pusher.send(payload, settings_push=source) == (True, "http_200")
    assert sent[-1] == master and probes == ["demo.example"]


@pytest.mark.parametrize("reply", [{"status": "ok", "mode": "master"}, {"status": "error", "mode": "receiver"}])
def test_initial_describe_does_not_infer_receiver(fixture, monkeypatch, reply):
    source, directory, cfg, payload, registration, user = fixture
    store = Store()
    calls = []

    def describe(body):
        calls.append(body)
        return reply

    monkeypatch.setattr(settings, "plugin_console_client", lambda *_a, **_kw: describe)
    assert source.prepare(cfg, payload, registration, store, {}) is payload
    assert source.prepare(cfg, payload, registration, store, {}) is payload
    assert len(calls) == 1
    invalid = make_master('{"roles":[]}') | {"sha256": "0" * 64}
    replace_snapshot(directory, invalid, user)
    assert source.prepare(cfg, payload, {**registration, "generation": 3}, store, {}) is payload
    assert len(calls) == 1


def test_concurrent_save_takes_precedence_over_initial_describe(fixture, monkeypatch):
    source, directory, cfg, payload, registration, user = fixture
    master = make_master('{"roles":[]}')

    def describe(body):
        replace_snapshot(directory, master, user)
        return {"status": "ok", "mode": "receiver"}

    monkeypatch.setattr(settings, "plugin_console_client", lambda *_a, **_kw: describe)
    assert source.prepare(cfg, payload, registration, Store(), {})["instances"][0]["settings_snapshots"] == {
        settings.KIND: master,
    }


def test_symlink_invalid_digest_and_ambiguous_root_do_not_publish(fixture):
    source, directory, cfg, payload, registration, user = fixture
    store = Store()
    assert source.prepare(cfg, payload, registration, store, {}) is payload
    target = directory / settings.FILENAME
    protected = source.root.parent / "unrelated.json"
    protected.write_text(json.dumps(make_master('{"roles":[]}')))
    target.symlink_to(protected)
    assert source.prepare(cfg, payload, registration, store, {}) is payload
    wrong = make_master('{"roles":[]}') | {"sha256": "0" * 64}
    replace_snapshot(directory, wrong, user)
    assert source.prepare(cfg, payload, registration, store, {}) is payload
    replace_snapshot(directory, make_master('{"roles":[]}'), user)
    ambiguous = {"instances": [payload["instances"][0], {**payload["instances"][0], "instance_uid": "duplicate"}]}
    assert source.prepare(cfg, ambiguous, registration, store, {}) is ambiguous
    assert json.loads(protected.read_text()) == make_master('{"roles":[]}')

    reassigned = {"instances": [{**payload["instances"][0], "instance_uid": "new-instance"}]}
    assert source.prepare(cfg, reassigned, registration, store, {}) is reassigned
    assert not target.exists()
    assert len(list(source.root.glob(".retired-*"))) == 1


def test_linux_watcher_wakes_for_atomic_save(tmp_path):
    watcher = settings.SnapshotWatch()
    try:
        if watcher.fd < 0:
            pytest.skip("Linux inotify is unavailable")
        directory = tmp_path / "instance"
        directory.mkdir()
        watcher.update({directory})
        directory.rename(tmp_path / "old-instance")
        directory.mkdir()
        watcher.update({directory})
        pending = directory / ".save.tmp"
        pending.touch()
        pending.replace(directory / settings.FILENAME)
        started = monotonic()
        watcher.wait(Event(), 8)
        assert monotonic() - started < 2
    finally:
        watcher.close()
