from contextlib import closing
import sqlite3
from threading import Event
from types import SimpleNamespace

from mcd_agent import communications


def test_registered_communications_reuses_outbound_state_and_stops(monkeypatch):
    cfg = SimpleNamespace(state_db_path="fixture.db", mcc_push_interval_sec=60)
    registrations = iter((None, {"generation": 3}))
    monkeypatch.setattr(communications, "load_config", lambda *a, **k: cfg)
    monkeypatch.setattr(communications, "registration_for_state", lambda *_: next(registrations))
    calls = []
    stop = Event()
    now = [0.0]
    monkeypatch.setattr(communications, "monotonic", lambda: now[0])
    monkeypatch.setattr(stop, "wait", lambda delay: now.__setitem__(0, now[0] + delay))

    def push(config, **options):
        calls.append((config, options))
        stop.set()
        return True, "ok"

    monkeypatch.setattr(communications, "push_state_now", push)
    communications.publish_registered_state("mcd.toml", stop)
    assert len(calls) == 1 and calls[0][0] is cfg
    assert calls[0][1]["include_signals"] is True


def test_registered_communications_logs_sqlite_location_without_sql(monkeypatch, caplog):
    cfg = SimpleNamespace(state_db_path="fixture.db", mcc_push_interval_sec=60)
    monkeypatch.setattr(communications, "load_config", lambda *a, **k: cfg)
    monkeypatch.setattr(communications, "registration_for_state", lambda *_: {"generation": 3})
    stop = Event()
    monkeypatch.setattr(stop, "wait", lambda *_: stop.set())

    def push(*args, **kwargs):
        with closing(sqlite3.connect(":memory:")) as conn:
            conn.execute("SELECT * FROM private_fixture_table")

    monkeypatch.setattr(communications, "push_state_now", push)
    communications.publish_registered_state("mcd.toml", stop)
    assert "stage=publish sqlite=SQLITE_ERROR source=test_registered_communications.py:" in caplog.text
    assert "private_fixture_table" not in caplog.text


def test_component_update_uses_separate_process_and_keeps_reporting(monkeypatch):
    cfg = SimpleNamespace(state_db_path="fixture.db", mcc_push_interval_sec=60, plugin_operations={"fixture": []})
    monkeypatch.setattr(communications, "load_config", lambda *a, **k: cfg)
    monkeypatch.setattr(communications, "registration_for_state", lambda *_: {"catalog_credential": "fixture"})
    now = [0.0]
    monkeypatch.setattr(communications, "monotonic", lambda: now[0])
    updates = []
    reports = []
    stop = Event()

    def start(args, **options):
        updates.append((args, options))
        return SimpleNamespace(poll=lambda: None)

    monkeypatch.setattr(communications.subprocess, "Popen", start)

    def publish(config, **options):
        reports.append(config)
        if len(reports) == 3:
            stop.set()
        return True, "ok"

    monkeypatch.setattr(communications, "push_state_now", publish)
    monkeypatch.setattr(stop, "wait", lambda delay: now.__setitem__(0, now[0] + delay))
    communications.publish_registered_state("mcd.toml", stop)
    assert reports == [cfg] * 3
    assert len(updates) == 1
    assert updates[0][0][1:] == ["-I", "-m", "mcd_agent.component_transport", "--config", "mcd.toml"]


def test_snapshot_wakeup_sends_fast_state_and_keeps_regular_deadline(monkeypatch):
    cfg = SimpleNamespace(state_db_path="fixture.db", mcc_push_interval_sec=60)
    now = [0.0]
    stop = Event()
    reports = []

    def wait(_stop, delay):
        now[0] += 0.1 if not now[0] else delay

    settings = SimpleNamespace(pending=False, watch=SimpleNamespace(wait=wait, close=lambda: None))
    monkeypatch.setattr(communications, "InstanceSettingsPush", lambda: settings)
    monkeypatch.setattr(communications, "monotonic", lambda: now[0])
    monkeypatch.setattr(communications, "load_config", lambda *_a, **_kw: cfg)
    monkeypatch.setattr(communications, "registration_for_state", lambda *_: {"generation": 3})

    def send(cfg, *, include_signals, settings_push, settings_sync):
        assert settings_push is settings
        reports.append((now[0], include_signals))
        if len(reports) == 3:
            stop.set()
        return True, "ok"

    monkeypatch.setattr(communications, "push_state_now", send)
    communications.publish_registered_state("mcd.toml", stop)

    assert reports == [(0.0, True), (0.1, False), (60.0, True)]
