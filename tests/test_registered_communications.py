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
    assert calls == [(cfg, {"include_signals": True, "registered_only": True})]
