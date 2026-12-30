from types import SimpleNamespace

from mcd_agent import api, registered_settings_sync as settings, state_push
from mcd_agent.instance_settings_push import ACK_KEY, BUNDLE


def test_ordinary_state_accepts_bound_settings_without_snapshot_upload(monkeypatch):
    binding = {"registration_id": "registration", "host_uid": "host", "agent_id": "agent", "generation": 1}
    registration = {**binding, "sequence": 3}
    master_sha = "a" * 64
    marks = {ACK_KEY: {"binding": binding, "instances": {
        "master.example": {"root": "/var/www/master", "mode": "master", "sha256": master_sha},
    }}}
    store = SimpleNamespace(get_runtime_sync=marks.get)
    payload = {"agent_capabilities": ["scheduled-external-plugin-v1"], "instances": [
        {"instance_uid": uid, "root": f"/var/www/{name}", "runtime": "host",
         "plugins": [{"bundle": BUNDLE, "version": version}], "plugin_inventory": {"status": "ok"}}
        for uid, name, version in [
            ("receiver.example", "receiver", "1.5.0"),
            ("legacy.example", "legacy", "1.4.2"),
            ("master.example", "master", "1.5.0"),
        ]
    ]}
    template = "082ef25d-c777-4140-a9b5-d989765b48bb"
    desired = [
        {"type": "advanced-permissions", "instance_uid": "receiver.example", "root": "/var/www/receiver",
         "template_id": template, "sha256": master_sha, "bootstrap_sha256": "b" * 64},
        {"type": "advanced-permissions", "instance_uid": "legacy.example", "root": "/var/www/legacy",
         "template_id": None, "sha256": None},
        {"type": "advanced-permissions", "instance_uid": "master.example", "root": "/wrong-root",
         "template_id": None, "sha256": None},
    ]
    observed = []
    status = {"sequence": 2, "status": "ok", "synchronization_desired": desired}
    config = SimpleNamespace(state_db_path="fixture")

    def post(_binding, path, body, *, timeout, read_result, max_result_bytes):
        assert path == "/api/v1/agent/state" and read_result and max_result_bytes > 8192
        assert body["agent_capabilities"] == ["scheduled-external-plugin-v1", settings.CAPABILITY]
        assert body["instances"] == payload["instances"]
        return True, "http_200", status

    monkeypatch.setattr(settings, "installed", lambda cfg: True)
    monkeypatch.setattr(api, "registration_for_state", lambda *_a, **_kw: registration)
    monkeypatch.setattr(api, "_post_registration", post)
    monkeypatch.setattr(state_push, "mark_state_snapshot_push_result_mysql", lambda *_a, **_kw: None)
    monkeypatch.setattr(state_push, "_ack_plugin_inventory_sync", lambda *_a: None)
    worker = settings.RegisteredSettingsSync()
    monkeypatch.setattr(worker, "_run", lambda *_a: observed.extend(_a[-1]))
    pusher = state_push.MCCStatePusher(config, runtime_store=store)
    try:
        assert pusher.send(payload, settings_sync=worker) == (True, "http_200")
        assert worker._work is None
        status["sequence"] = 3
        assert pusher.send(payload, settings_sync=worker) == (True, "http_200")
        worker._work.result(timeout=2)
    finally:
        worker.close()
    assert [job["instance_uid"] for job in observed] == ["receiver.example", "legacy.example", "master.example"]
    assert observed[0]["bootstrap_sha256"] == "b" * 64
    assert observed[1]["bootstrap_enabled"] == "false" and observed[1]["template_id"] == ""
    assert observed[2]["mode"] == "master" and observed[2]["sha256"] == master_sha
    assert payload["agent_capabilities"] == ["scheduled-external-plugin-v1"]
