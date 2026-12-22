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


def test_non_https_is_rejected_without_transport():
    for url in ("http://mcc.example", "https://user:pass@mcc.example", "https://mcc.example/other"):
        with pytest.raises(ValueError, match="exact HTTPS"):
            ops._base_url(SimpleNamespace(mcc_url=url))
