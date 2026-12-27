from threading import Event
from types import SimpleNamespace

from mcd_agent import communications, self_update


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


def test_updater_timer_obeys_disabled_policy(monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("disabled updater spent a check cycle")

    monkeypatch.setattr(self_update, "maybe_auto_update", forbidden)
    assert self_update.run_update_tick(SimpleNamespace(mcd_auto_update_enabled=False)) == {"status": "disabled"}
