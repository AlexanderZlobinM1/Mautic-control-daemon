from collections import deque
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import patch

from mcd_agent import daemon
from mcd_agent.config import load_config


class _Store:
    def __init__(self):
        self.values = {}

    def get_runtime_sync(self, key):
        return self.values.get(key)

    def put_runtime_sync(self, key, value):
        self.values[key] = value


def _config(**overrides):
    values = {
        "dispatch_interval_sec": 1.0,
        "empty_leads_cleanup_enabled": True,
        "empty_leads_cleanup_interval_sec": 900,
        "empty_leads_cleanup_batch_size": 5000,
        "empty_leads_cleanup_min_contact_age_days": 7,
        "empty_leads_cleanup_max_runs_per_window": 0,
        "empty_leads_cleanup_quiet_window_min": 660,
        "empty_leads_cleanup_instance_settings": {},
        "enable_page_hits_orphan_cleanup": False,
        "page_hits_orphan_cleanup_instance_settings": {},
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _inst(root):
    return SimpleNamespace(root=root, instance_uid=root.rsplit("/", 1)[-1], db=object())


def _maps():
    return {
        "empty_leads_cleanup_state_cache": {},
    }


def test_scheduler_starts_first_due_cleanup_in_service_ring(tmp_path, monkeypatch):
    config_path = tmp_path / "mcd.toml"
    config_path.write_text(
        "[profile]\nname = 'custom'\n"
        "[runtime]\nempty_leads_cleanup_enabled = true\n"
        f"state_db_path = '{tmp_path / 'state.db'}'\n",
        encoding="utf-8",
    )
    config = load_config(str(config_path), allow_recover_from_mcc=False)
    install = _inst(str(tmp_path / "mautic"))
    inventory = SimpleNamespace(list_instances=lambda: [install])
    stop = Event()
    attempted = Event()
    results = []

    def run_item(worker_config, _store, instance, _ring, **_kwargs):
        results.append((worker_config, instance))
        attempted.set()
        return "idle"

    def start_thread(thread):
        original_start(thread)
        if thread.name == "mcd-maintenance-cleanup-ring":
            attempted.wait(timeout=4)
            stop.set()

    original_start = Thread.start
    monkeypatch.setattr(Thread, "start", start_thread)
    monkeypatch.setattr(daemon, "InstanceInventory", lambda *_args: inventory)
    monkeypatch.setattr(daemon, "ensure_seeded", lambda *_args: 1)
    monkeypatch.setattr(daemon, "_ensure_mcd_service_kill_mode", lambda: False)
    monkeypatch.setattr(daemon, "ensure_managed_web_firewall_loopback", lambda: {})
    monkeypatch.setattr(daemon, "_apply_instance_runtime_guard", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(daemon, "_run_empty_leads_cleanup_ring_item", run_item)

    daemon.run_loop(config, single_cycle=True, scheduler_only=True, _test_stop_event=stop)

    assert results == [(config, install)]


def test_admission_reads_all_live_instances_and_round_robins_without_dispatch_roots():
    store = _Store()
    ring = deque()
    installs = [_inst(f"/var/www/instance-{index}") for index in range(60)]
    live = daemon._maintenance_cleanup_ring_admit(
        _config(),
        installs,
        store,
        ring,
        now=1000.0,
    )

    assert list(live) == [inst.root for inst in installs]
    assert len(ring) == 60
    assert ring[0] == (installs[0].root, "empty_leads_cleanup")
    daemon._maintenance_cleanup_ring_reconcile(
        _config(),
        ring,
        installs,
        completed_item=(installs[0].root, "empty_leads_cleanup"),
    )
    assert ring[0] == (installs[1].root, "empty_leads_cleanup")


def test_service_ring_admission_is_independent_of_scheduler_root_gate():
    store = _Store()
    ring = deque()
    inst = SimpleNamespace(
        root="/var/www/registered-instance",
        instance_uid="registered-instance",
        db=object(),
        runtime="host",
        console_path="/var/www/registered-instance/bin/console",
    )

    live = daemon._maintenance_cleanup_ring_admit(
        _config(),
        [inst],
        store,
        ring,
        now=1000.0,
    )

    assert live[inst.root] is inst
    assert list(ring) == [(inst.root, "empty_leads_cleanup")]


def test_continuous_ring_for_34_instances_does_not_consume_regular_admission_turn():
    store = _Store()
    installs = [_inst(f"/var/www/instance-{index}") for index in range(34)]
    ring = deque()
    regular_root = installs[0].root
    peer_root = installs[1].root
    daemon._set_scheduler_distribution_roots([regular_root, peer_root], worker_slots=1, cursor=0)
    try:
        daemon._maintenance_cleanup_ring_admit(_config(), installs, store, ring, now=1000.0)
        for _ in range(len(installs) * 2):
            completed = ring[0]
            daemon._maintenance_cleanup_ring_reconcile(
                _config(),
                ring,
                installs,
                completed_item=completed,
            )

        assert len(ring) == 34
        assert daemon._scheduler_shared_admission_allowed(regular_root, "segment") is True
        assert daemon._SCHEDULER_DISTRIBUTION_SERVED_ROOTS == set()
    finally:
        daemon._set_scheduler_distribution_roots([], worker_slots=1)


def test_ring_survives_restart_and_runtime_sync_does_not_clear_it():
    store = _Store()
    original = deque([("/var/www/a", "empty_leads_cleanup"), ("/var/www/b", "page_hits_orphan_cleanup")])
    daemon._maintenance_cleanup_ring_save(store, original, now_ts=1000.0)

    restored = daemon._maintenance_cleanup_ring_load(store)

    assert list(restored) == list(original)
    assert store.values[daemon._MAINTENANCE_CLEANUP_RING_KEY]["schema"] == daemon._MAINTENANCE_CLEANUP_RING_SCHEMA
    assert store.values[daemon._MAINTENANCE_CLEANUP_RING_KEY]["cursor"] == list(original[0])


def test_admission_publishes_all_enabled_cleanup_tiles_without_due_gate():
    store = _Store()
    ring = deque()
    config = _config(enable_page_hits_orphan_cleanup=True)

    daemon._maintenance_cleanup_ring_admit(
        config,
        [_inst("/var/www/a"), _inst("/var/www/b")],
        store,
        ring,
        now=1.0,
    )

    assert list(ring) == [
        ("/var/www/a", "empty_leads_cleanup"),
        ("/var/www/a", "page_hits_orphan_cleanup"),
        ("/var/www/b", "empty_leads_cleanup"),
        ("/var/www/b", "page_hits_orphan_cleanup"),
    ]


def test_ring_reconcile_requeues_completed_zero_delete_item_and_applies_tile_changes():
    ring = deque([
        ("/var/www/a", "empty_leads_cleanup"),
        ("/var/www/b", "empty_leads_cleanup"),
    ])
    config = _config(
        empty_leads_cleanup_instance_settings={
            "b": {"enabled": False},
            "c": {"enabled": True},
        },
    )

    daemon._maintenance_cleanup_ring_reconcile(
        config,
        ring,
        [_inst("/var/www/a"), _inst("/var/www/b"), _inst("/var/www/c")],
        completed_item=("/var/www/a", "empty_leads_cleanup"),
    )

    assert list(ring) == [
        ("/var/www/c", "empty_leads_cleanup"),
        ("/var/www/a", "empty_leads_cleanup"),
    ]


def test_ring_pause_gate_blocks_only_next_item():
    assert daemon._maintenance_cleanup_ring_paused(False, False) is False
    assert daemon._maintenance_cleanup_ring_paused(True, False) is True
    assert daemon._maintenance_cleanup_ring_paused(False, True) is True


def test_idle_backoff_waits_for_a_complete_no_work_round_and_delete_resets_it():
    first = ("/var/www/a", "empty_leads_cleanup")
    second = ("/var/www/b", "page_hits_orphan_cleanup")
    ring = deque([first, second])
    idle_items = set()

    assert daemon._maintenance_cleanup_idle_round_complete(ring, idle_items, first, "idle") is False
    assert idle_items == {first}
    assert daemon._maintenance_cleanup_idle_round_complete(ring, idle_items, second, "delete") is False
    assert idle_items == set()
    assert daemon._maintenance_cleanup_idle_round_complete(ring, idle_items, first, "idle") is False
    assert daemon._maintenance_cleanup_idle_round_complete(ring, idle_items, second, "idle") is True
    assert idle_items == set()


def test_single_idle_item_uses_bounded_backoff_without_leaving_fifo():
    item = ("/var/www/mautic", "empty_leads_cleanup")
    ring = deque([item])
    idle_items = set()

    assert daemon._maintenance_cleanup_idle_round_complete(ring, idle_items, item, "idle") is True
    assert list(ring) == [item]
    assert daemon._maintenance_cleanup_idle_backoff_sec(_config(dispatch_interval_sec=1.0)) == 5.0
    assert daemon._maintenance_cleanup_idle_backoff_sec(_config(dispatch_interval_sec=60.0)) == 30.0


def test_empty_idle_next_due_is_durable_and_cursor_advances_until_due():
    store = _Store()
    first = ("/var/www/a", "empty_leads_cleanup")
    second = ("/var/www/b", "empty_leads_cleanup")
    ring = deque([first, second])
    cache = {}
    daemon._empty_leads_cleanup_state_save(
        store,
        cache,
        first[0],
        status="idle",
        now_ts=1000.0,
        next_retry_at=87400.0,
        receipt={"event": "idle", "deleted": 0, "next_due": 87400.0},
    )

    selected, wait_sec = daemon._maintenance_cleanup_next_due_item(
        ring, store, cache, now=1001.0,
    )
    assert selected == second
    assert wait_sec == 0.0
    assert ring[0] == second

    ring = deque([first])
    selected, wait_sec = daemon._maintenance_cleanup_next_due_item(
        ring, store, {}, now=1001.0,
    )
    assert selected is None
    assert wait_sec == 30.0
    selected, wait_sec = daemon._maintenance_cleanup_next_due_item(
        ring, store, {}, now=87400.0,
    )
    assert selected == first
    assert wait_sec == 0.0


def test_deferred_empty_item_counts_as_no_work_for_mixed_ring_backoff():
    store = _Store()
    deferred = ("/var/www/a", "empty_leads_cleanup")
    due_peer = ("/var/www/b", "page_hits_orphan_cleanup")
    ring = deque([deferred, due_peer])
    cache = {}
    idle_items = set()
    daemon._empty_leads_cleanup_state_save(
        store,
        cache,
        deferred[0],
        status="idle",
        now_ts=1000.0,
        next_retry_at=87400.0,
        receipt={"event": "idle", "deleted": 0, "next_due": 87400.0},
    )

    selected, wait_sec = daemon._maintenance_cleanup_next_due_item(
        ring, store, cache, idle_items, now=1001.0,
    )
    assert selected == due_peer
    assert wait_sec == 0.0
    assert idle_items == {deferred}
    assert daemon._maintenance_cleanup_idle_round_complete(
        ring, idle_items, due_peer, "idle",
    ) is True


def test_page_hits_zero_delete_has_independent_daily_due_and_is_not_selected():
    store = _Store()
    item = ("/var/www/a", "page_hits_orphan_cleanup")
    ring = deque([item])
    daemon._maintenance_cleanup_receipt_save(
        store,
        item[0],
        item[1],
        {"event": "idle", "deleted": 0, "notification_deleted": 0, "next_due": 87400.0},
        finished_at=1000.0,
    )

    selected, wait_sec = daemon._maintenance_cleanup_next_due_item(
        ring, store, {}, now=1001.0,
    )
    assert selected is None
    assert wait_sec == 30.0
    selected, wait_sec = daemon._maintenance_cleanup_next_due_item(
        ring, store, {}, now=87400.0,
    )
    assert selected == item
    assert wait_sec == 0.0


def test_page_hits_zero_delete_receipt_sets_daily_next_due():
    store = _Store()
    item = ("/var/www/a", "page_hits_orphan_cleanup")
    ring = deque([item])
    inst = _inst(item[0])
    config = _config(enable_page_hits_orphan_cleanup=True)
    db = SimpleNamespace(
        orphan_page_hits_cleanup_index_ready=lambda: True,
        try_acquire_orphan_page_hits_cleanup_lock=lambda: object(),
        preview_orphan_page_hits_batch=lambda **_kwargs: {"preview_count": 0},
        delete_orphan_page_hit_notifications=lambda **_kwargs: {"deleted": 0},
        release_orphan_page_hits_cleanup_lock=lambda _lock: None,
    )

    with patch.object(daemon, "MauticDB", return_value=db):
        outcome = daemon._run_page_hits_cleanup_ring_item(
            config,
            store,
            inst,
            ring,
            now=1000.0,
            now_utc=daemon.datetime(2026, 11, 27, tzinfo=daemon.timezone.utc),
            ring_position=0,
        )

    receipt = store.values[daemon._maintenance_cleanup_receipt_key(*item)]
    assert outcome == "idle"
    assert receipt["deleted"] == 0
    assert receipt["notification_deleted"] == 0
    assert receipt["next_due"] == 87400.0


def test_page_hits_missing_required_index_is_created_before_cleanup():
    store = _Store()
    item = ("/var/www/a", "page_hits_orphan_cleanup")
    ring = deque([item])
    inst = _inst(item[0])
    config = _config(enable_page_hits_orphan_cleanup=True)
    readiness = iter((False, True))
    db = SimpleNamespace(
        orphan_page_hits_cleanup_index_ready=lambda: next(readiness),
        try_acquire_orphan_page_hits_cleanup_lock=lambda: object(),
        preview_orphan_page_hits_batch=lambda **_kwargs: {"preview_count": 0},
        delete_orphan_page_hit_notifications=lambda **_kwargs: {"deleted": 0},
        release_orphan_page_hits_cleanup_lock=lambda _lock: None,
    )

    with patch.object(daemon, "MauticDB", return_value=db), patch.object(
        daemon,
        "ensure_mautic_db_index_to_install",
        return_value={
            "status": "applied",
            "reason": "created",
            "index": "idx_mcd_ph_lead_date",
            "table": "page_hits",
            "columns": ["lead_id", "date_hit", "id"],
        },
    ) as ensure_index:
        outcome = daemon._run_page_hits_cleanup_ring_item(
            config,
            store,
            inst,
            ring,
            now=1000.0,
            now_utc=daemon.datetime(2026, 11, 27, tzinfo=daemon.timezone.utc),
            ring_position=0,
        )

    receipt = store.values[daemon._maintenance_cleanup_receipt_key(*item)]
    assert outcome == "idle"
    ensure_index.assert_called_once_with(inst, index_name="idx_mcd_ph_lead_date")
    assert receipt["managed_index"]["status"] == "applied"
    assert receipt["next_due"] == 87400.0


def test_page_hits_index_creation_failure_is_visible_once_per_day():
    store = _Store()
    item = ("/var/www/a", "page_hits_orphan_cleanup")
    ring = deque([item])
    inst = _inst(item[0])
    config = _config(enable_page_hits_orphan_cleanup=True)
    db = SimpleNamespace(orphan_page_hits_cleanup_index_ready=lambda: False)

    with patch.object(daemon, "MauticDB", return_value=db), patch.object(
        daemon,
        "ensure_mautic_db_index_to_install",
        return_value={
            "status": "error",
            "reason": "managed_index_shape_mismatch",
            "index": "idx_mcd_ph_lead_date",
        },
    ):
        outcome = daemon._run_page_hits_cleanup_ring_item(
            config,
            store,
            inst,
            ring,
            now=1000.0,
            now_utc=daemon.datetime(2026, 11, 27, tzinfo=daemon.timezone.utc),
            ring_position=0,
        )

    receipt = store.values[daemon._maintenance_cleanup_receipt_key(*item)]
    assert outcome == "failed"
    assert receipt["reason"] == "managed_index_shape_mismatch"
    assert receipt["next_due"] == 87400.0
    selected, wait_sec = daemon._maintenance_cleanup_next_due_item(
        ring, store, {}, now=1001.0,
    )
    assert selected is None
    assert wait_sec == 30.0
    selected, wait_sec = daemon._maintenance_cleanup_next_due_item(
        ring, store, {}, now=1001.0,
    )
    assert selected is None
    assert wait_sec == 30.0


def test_empty_cleanup_ring_receipt_contains_effective_settings_and_requeues_batch():
    store = _Store()
    ring = deque([("/var/www/a", "empty_leads_cleanup")])
    maps = _maps()
    maps["empty_leads_cleanup_state_cache"]["/var/www/a"] = {"finished_at": 900.0, "attempts": 2}
    inst = _inst("/var/www/a")
    config = _config()

    with patch.object(
        daemon,
        "delete_empty_leads_safely",
        return_value={"total_deleted": 3, "cutoff_utc": "2026-11-20 00:00:00"},
    ):
        outcome = daemon._run_empty_leads_cleanup_ring_item(
            config,
            store,
            inst,
            ring,
            now=1000.0,
            now_utc=daemon.datetime(2026, 11, 27, tzinfo=daemon.timezone.utc),
            ring_position=0,
            empty_leads_cleanup_state_cache=maps["empty_leads_cleanup_state_cache"],
        )

    key = daemon._maintenance_cleanup_receipt_key("/var/www/a", "empty_leads_cleanup")
    receipt = store.values[key]
    assert receipt["root"] == "/var/www/a"
    assert receipt["service"] == "empty_leads_cleanup"
    assert receipt["previous_finished_at"] == 900.0
    assert receipt["min_contact_age_days"] == 7
    assert receipt["cutoff_utc"] == "2026-11-20 00:00:00"
    assert receipt["effective_settings"]["batch_size"] == 5000
    assert receipt["effective_settings"]["schedule_mode"] == "continuous_ring"
    assert receipt["schedule_occurrence"] == "ring"
    assert "interval_sec" not in receipt["effective_settings"]
    assert "schedule_type" not in receipt["effective_settings"]
    assert "cron_expr" not in receipt["effective_settings"]
    assert "max_runs_per_window" not in receipt["effective_settings"]
    assert outcome == "delete"
    assert list(ring) == [("/var/www/a", "empty_leads_cleanup")]


def test_page_hits_ring_ignores_legacy_schedule_fields():
    config = _config(
        enable_page_hits_orphan_cleanup=True,
        page_hits_orphan_cleanup_interval_sec=1,
        page_hits_orphan_cleanup_instance_settings={
            "a": {
                "enabled": True,
                "interval_sec": 1,
                "schedule_type": "cron",
                "cron_expr": "0 2 * * *",
                "max_runs_per_window": 1,
                "batch_size": 123,
            }
        },
    )
    setting = daemon._page_hits_orphan_cleanup_effective_setting(config, _inst("/var/www/a"))
    assert setting[0] is True
    assert setting[1] == "continuous_ring"
    assert setting[5] == 123


def test_nightly_window_admission_supports_overnight_boundaries_and_continuous_ring():
    store = _Store()
    inst = _inst("/var/www/a")
    config = _config(
        enable_page_hits_orphan_cleanup=True,
        empty_leads_cleanup_instance_settings={
            "a": {
                "schedule_mode": "nightly_window",
                "window_start": "22:00",
                "window_end": "09:00",
            }
        },
        page_hits_orphan_cleanup_instance_settings={
            "a": {
                "schedule_mode": "continuous_ring",
            }
        },
    )
    at_start = daemon.datetime(2026, 11, 28, 22, 0, tzinfo=daemon.timezone.utc).timestamp()
    ring = deque()
    daemon._maintenance_cleanup_ring_admit(config, [inst], store, ring, now=at_start)
    assert list(ring) == [
        (inst.root, "empty_leads_cleanup"),
        (inst.root, "page_hits_orphan_cleanup"),
    ]

    at_end = daemon.datetime(2026, 11, 29, 9, 0, tzinfo=daemon.timezone.utc).timestamp()
    ring.clear()
    daemon._maintenance_cleanup_ring_admit(config, [inst], store, ring, now=at_end)
    assert list(ring) == [(inst.root, "page_hits_orphan_cleanup")]


def test_empty_cleanup_zero_delete_is_idle_with_daily_next_due():
    store = _Store()
    ring = deque([("/var/www/a", "empty_leads_cleanup")])
    maps = _maps()
    inst = _inst("/var/www/a")

    with patch.object(
        daemon,
        "delete_empty_leads_safely",
        return_value={"total_deleted": 0, "cutoff_utc": "2026-11-20 00:00:00"},
    ):
        outcome = daemon._run_empty_leads_cleanup_ring_item(
            _config(),
            store,
            inst,
            ring,
            now=1000.0,
            now_utc=daemon.datetime(2026, 11, 27, tzinfo=daemon.timezone.utc),
            ring_position=0,
            empty_leads_cleanup_state_cache=maps["empty_leads_cleanup_state_cache"],
        )

    receipt = store.values[daemon._maintenance_cleanup_receipt_key("/var/www/a", "empty_leads_cleanup")]
    assert receipt["event"] == "idle"
    assert receipt["deleted"] == 0
    assert receipt["next_due"] == 87400.0
    assert outcome == "idle"
    assert list(ring) == [("/var/www/a", "empty_leads_cleanup")]
    state = maps["empty_leads_cleanup_state_cache"]["/var/www/a"]
    assert state["status"] == "idle"
    assert state["next_retry_at"] == 87400.0


def test_zero_age_cleanup_passes_no_cutoff_but_receipts_current_cutoff():
    store = _Store()
    ring = deque([("/var/www/a", "empty_leads_cleanup")])
    maps = _maps()
    inst = _inst("/var/www/a")
    config = _config(
        empty_leads_cleanup_min_contact_age_days=7,
        empty_leads_cleanup_instance_settings={"a": {"min_contact_age_days": 0}},
    )

    with patch.object(
        daemon,
        "delete_empty_leads_safely",
        return_value={"total_deleted": 1, "cutoff_utc": None, "age_filter_enabled": False},
    ) as delete:
        daemon._run_empty_leads_cleanup_ring_item(
            config,
            store,
            inst,
            ring,
            now=1000.0,
            now_utc=daemon.datetime(2026, 11, 27, tzinfo=daemon.timezone.utc),
            ring_position=0,
            empty_leads_cleanup_state_cache=maps["empty_leads_cleanup_state_cache"],
        )

    assert delete.call_args.kwargs["cutoff_utc"] is None
    receipt = store.values[daemon._maintenance_cleanup_receipt_key("/var/www/a", "empty_leads_cleanup")]
    assert receipt["min_contact_age_days"] == 0
    assert receipt["cutoff_utc"] == "2026-11-27 00:00:00"
