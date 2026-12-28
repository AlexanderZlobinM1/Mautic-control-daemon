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
    monkeypatch.setattr(stop, "wait", lambda *_: None)

    def push(config, **options):
        calls.append((config, options))
        stop.set()
        return True, "ok"

    monkeypatch.setattr(communications, "push_state_now", push)
    communications.publish_registered_state("mcd.toml", stop)
    assert calls == [(cfg, {"include_signals": True})]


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
