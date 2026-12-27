from types import SimpleNamespace
import sqlite3
import time
from uuid import uuid4

import pytest

from mcd_agent import mcc_instance_operations as ops


@pytest.fixture
def job():
    return {"schema": ops.SCHEMA, "job_id": str(uuid4()), "agent_id": "one",
            "host_fingerprint": "sha256:" + "a" * 64, "operation_id": "mautic-console:segment_update",
            "instance": {"instance_uid": "instance", "application_root": "/site", "primary_domain": "site.example"},
            "expires_at": int(time.time()) + 600, "entity_id": 25, "operation_digest": "sha256:" + "b" * 64}


def test_poll_replays_durable_receipt_without_running_twice(tmp_path, monkeypatch, job):
    cfg = SimpleNamespace(state_db_path=str(tmp_path / "mcd.db"))
    monkeypatch.setattr(ops, "local_enrollment", lambda _: {
        "host_name": "host", "agent_id": job["agent_id"], "host_fingerprint": job["host_fingerprint"], "token": "token"})
    sent = []
    calls = []

    def post(_cfg, route, payload, _token):
        if route == "poll":
            return {"job": job}
        sent.append(payload)
        if len(sent) == 1:
            raise OSError("TLS reply lost")
        return {"status": "accepted"}

    def execute(_cfg, value):
        calls.append(value["job_id"])
        return 0, "completed"

    monkeypatch.setattr(ops, "_post", post)
    with pytest.raises(OSError):
        ops.poll_once(cfg, executor=execute)
    assert ops.poll_once(cfg, executor=execute) == "replayed_receipt"
    assert calls == [job["job_id"]]
    assert sent[0] == sent[1]
    assert sent[0]["return_code"] == 0


def test_interrupted_job_is_not_replayed(tmp_path, monkeypatch, job):
    cfg = SimpleNamespace(state_db_path=str(tmp_path / "mcd.db"))
    monkeypatch.setattr(ops, "local_enrollment", lambda _: {
        "host_name": "host", "agent_id": job["agent_id"], "host_fingerprint": job["host_fingerprint"], "token": "token"})
    monkeypatch.setattr(ops, "_post", lambda cfg, route, value, token: {"job": job} if route == "poll" else {})
    with pytest.raises(KeyboardInterrupt):
        ops.poll_once(cfg, executor=lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    assert ops.poll_once(cfg, executor=lambda *_: pytest.fail("operation was replayed")) == "interrupted"
    with sqlite3.connect(cfg.state_db_path) as db:
        assert 'interrupted' in db.execute("select result from mcc_instance_operations").fetchone()[0]


def test_transport_rejects_foreign_host_and_arbitrary_shell(job):
    assert ops._job_allowed(job, job)
    assert not ops._job_allowed({**job, "argv": ["/bin/sh"]}, job)
    assert not ops._job_allowed({**job, "agent_id": "foreign"}, job)
    assert ops.execute_job(None, {**job, "operation_id": "mautic-admin:reset_password"}) == (2, "unsupported")


def test_local_runtime_rechecks_selected_uid_and_operation_digest(monkeypatch, job):
    target = job["instance"]
    observed = {"operation_id": job["operation_id"], "provider": "native"}
    seen = []

    def support(_cfg, **scope):
        seen.append(scope)
        return {"status": "ok", "instance": target, "operations": [observed]}

    monkeypatch.setattr(ops, "collect_operation_support", support)
    assert ops.execute_job(None, job) == (2, "unsupported")
    assert seen == [{"operation": job["operation_id"], "instance_uid": "instance",
                     "expected_root": "/site", "expected_domain": "site.example"}]


def test_push_registration_retries_same_token_and_enables_poll(tmp_path, monkeypatch):
    cfg = SimpleNamespace(state_db_path=str(tmp_path / "mcd.db"), agent_id="agent",
                          mcc_url="https://mcc.example", mcc_token="legacy")
    sent = []

    def post(config, route, body, token):
        if route == "poll":
            assert token == sent[0]["agent_token"]
            return {"job": None}
        assert route == "register-push" and token == "legacy"
        sent.append(body)
        if len(sent) == 1:
            raise OSError("lost response")
        return {"status": "registered"}

    monkeypatch.setattr(ops, "_post", post)
    with pytest.raises(OSError):
        ops.register(cfg, "host", "", via_push=True)
    ops.retry_push_registration(cfg)
    assert sent[0] == sent[1]
    assert ops.local_enrollment(cfg)["host_name"] == "host"
    assert ops.poll_once(cfg) == "idle"


def test_non_https_is_rejected_without_transport():
    for url in ("http://mcc.example", "https://user:pass@mcc.example", "https://mcc.example/other"):
        with pytest.raises(ValueError, match="exact HTTPS"):
            ops._base_url(SimpleNamespace(mcc_url=url))


def test_plugin_https_uses_native_queue_after_lost_ack(tmp_path, monkeypatch, job):
    from contextlib import closing

    from mcd_agent import cli, plugin_jobs
    from mcd_agent.daemon import TaskStore

    cfg = SimpleNamespace(state_db_path=str(tmp_path / "mcd.db"),
                          config_file_path=str(tmp_path / "mcd.toml"), command_timeout_sec=60, mcc_host_name="host")
    job.update(job_id="operator-plugin-id", operation_id=ops.PLUGIN_OPERATION, entity_id=None)
    job["plugin_request"] = {
        "instance_uid": "instance", "operation_id": job["job_id"], "action": "install",
        "selections": [{"plugin_uid": "queue-probe", "package_uid": "queue-probe-m7", "sha256": "a" * 64}],
    }
    observed = {"operation_id": ops.PLUGIN_OPERATION, "provider": "native", "context": {"receipt": {}}}
    job["operation_digest"] = ops._operation_digest({
        **observed, "context": {"receipt": {"delivery": ops.PLUGIN_DELIVERY}},
    })
    monkeypatch.setattr(ops, "local_enrollment", lambda _: {
        "host_name": "host", "agent_id": job["agent_id"], "host_fingerprint": job["host_fingerprint"], "token": "token",
    })
    monkeypatch.setattr(ops, "collect_operation_support", lambda *args, **kwargs: {
        "status": "ok", "instance": job["instance"], "operations": [observed],
    })
    monkeypatch.setattr(cli, "_select_instance_for_ops", lambda *_: SimpleNamespace(instance_uid="instance", root="/site"))
    monkeypatch.setattr(cli, "plugin_filesystem_component_preflight", lambda *args, **kwargs: {"status": "ready"})
    sent = []

    def post(_cfg, route, payload, _token):
        if route == "poll":
            return {"job": job}
        sent.append(payload)
        if len(sent) == 1:
            raise OSError("ack lost")
        return {}

    monkeypatch.setattr(ops, "_post", post)
    with pytest.raises(OSError, match="ack lost"):
        ops.poll_once(cfg)
    assert ops.poll_once(cfg) == "plugin_status"
    assert sent[0] == sent[1]
    with closing(TaskStore(cfg.state_db_path, cfg)) as store:
        rows = store.pending_manual_requests("/site")
        assert len(rows) == 1
        assert rows[0]["task_type"] == "plugins_apply"
        argv = rows[0]["command_str"].split("\x1f")
        assert argv[1] == "plugins" and "--machine-result" in argv
        assert argv[argv.index("--instance-uid") + 1] == "instance"
        assert "--expected-packages" in argv
        request_id = rows[0]["id"]
        assert store.cancel_manual_request(request_id)
        record = store.get_runtime_sync(plugin_jobs.runtime_key(job["job_id"]))
        assert record["request_id"] == request_id
    assert ops.poll_once(cfg) == "plugin_status"
    assert sent[-1]["plugin_status"]["status"] == "cancelled"
    assert ops.poll_once(cfg) == "replayed_receipt"


def test_plugin_intent_does_not_allow_routing_or_command_fields(job):
    job.update(operation_id=ops.PLUGIN_OPERATION, entity_id=None)
    job["plugin_request"] = {
        "instance_uid": "foreign", "operation_id": job["job_id"], "action": "install",
        "selections": [{"plugin_uid": "queue-probe", "package_uid": "queue-probe-m7", "sha256": "a" * 64}],
    }
    with pytest.raises(ValueError, match="plugin_request_invalid"):
        ops._plugin_request(job)
    job["plugin_request"].update(instance_uid="instance", argv=["/bin/sh"])
    with pytest.raises(ValueError, match="plugin_request_invalid"):
        ops._plugin_request(job)
