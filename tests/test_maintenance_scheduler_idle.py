"""Run the production worker loops with bounded clocks and isolated pause flags."""
import ast
import inspect
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mcd_agent import daemon
from mcd_agent.time_scheduler import TimeTaskSpec, WallClockDispatcher, state_key


@pytest.fixture(scope="module")
def source_tree():
    return ast.parse(inspect.getsource(daemon))


def worker(source_tree, name, environment):
    node = next(n for n in ast.walk(source_tree)
                if isinstance(n, ast.FunctionDef) and n.name == name)
    node = ast.FunctionDef(name=node.name, args=node.args,
                          body=[ast.Global(names=n.names) if isinstance(n, ast.Nonlocal) else n for n in node.body],
                          decorator_list=[], returns=node.returns)
    namespace = dict(vars(daemon))
    namespace.update(environment)
    exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])),
                 "<maintenance-worker>", "exec"), namespace)
    return namespace[name]


class ClockEvent:
    def __init__(self, after_wait, count=0):
        self.count = count
        self.stopped = False
        self.after_wait = after_wait
        self.timeouts = []

    def is_set(self):
        return self.stopped

    def wait(self, timeout=None):
        self.timeouts.append(timeout)
        self.count += 1
        self.after_wait(self)

    def clear(self):
        pass


@pytest.mark.parametrize("blocker", ["maintenance", "backup", "route"])
def test_refill_waits_on_every_paused_pass_and_resumes(source_tree, tmp_path, blocker):
    pause = tmp_path / "scheduler.pause"
    if blocker == "maintenance":
        pause.touch()
    busy = [True]
    admitted = []
    # A running child remains owned by the lifecycle lane during the pause.
    running = {"child": SimpleNamespace(pid=123, progress=41)}
    def after_wait(event):
        running["child"].progress += 1
        if event.count == 3:
            pause.unlink(missing_ok=True)
            busy[0] = False
        if event.count == 4:
            event.stopped = True
    stopped = ClockEvent(after_wait)
    cfg = SimpleNamespace(scheduler_pause_flag_path=str(pause), backup_enabled=blocker == "backup",
                          dispatch_interval_sec=1)
    scan = Mock(side_effect=lambda items: admitted.append(tuple(items)) or [])
    notify = Mock()
    run = worker(source_tree, "_ordinary_persisted_refill_worker", dict(
        config=cfg, control_stop_event=stopped, _test_stop_event=None,
        ordinary_refill_wakeup=stopped, installs=list(range(34)), running=running,
        _scheduler_set_refill_priority_notifier=notify,
        _scheduler_clear_refill_priority_notifier=Mock(),
        cluster_route_allows=lambda *args: not (blocker == "route" and busy[0]),
        backup_lock_active=lambda *args: busy[0],
        _backup_dispatch_pause_state=lambda *args, **kwargs: (busy[0] and blocker == "backup", "test"),
        _scheduler_runnable_installs=scan,
    ))
    run()
    assert stopped.timeouts == [1, 1, 1, 1]
    assert len(admitted) == 1 and len(admitted[0]) == 34
    assert running["child"].progress == 45 and running["child"].pid == 123


def test_wall_clock_does_not_attempt_or_persist_while_maintenance_and_resumes(source_tree, tmp_path):
    pause = tmp_path / "scheduler.pause"
    pause.touch()
    def after_wait(event):
        if event.count == 3:
            pause.unlink()
        if event.count == 4:
            event.stopped = True
    stop = ClockEvent(after_wait)
    cfg = SimpleNamespace(scheduler_pause_flag_path=str(pause), dispatch_interval_sec=1)
    dispatcher = Mock(tick=Mock(return_value=[]))
    snapshot = Mock(return_value=["ready"])
    worker(source_tree, "_wall_clock_dispatch_worker", dict(
        config=cfg, wall_clock_stop_event=stop, _test_stop_event=None,
        wall_clock_specs=[], wall_clock_specs_refreshed_at=0,
        _wall_clock_specs_snapshot=snapshot, wall_clock_dispatcher=dispatcher,
    ))()
    assert stop.timeouts == [1, 1, 1, 1]
    snapshot.assert_called_once()
    dispatcher.tick.assert_called_once()


def test_paused_main_round_preserves_queues_fairness_and_skips_all_roots(source_tree):
    node = next(n for n in ast.walk(source_tree) if isinstance(n, ast.If)
                and ast.unparse(n.test) == "dispatch_pause"
                and any(isinstance(c, ast.Assign) and any(
                    isinstance(t, ast.Name) and t.id == "dispatch_installs" for t in c.targets)
                        for c in n.body))
    store = Mock()
    queue = [1, 2, 3]
    fairness = {"cursor": 7}
    namespace = dict(dispatch_pause=True, store=store, queue=queue, fairness=fairness)
    exec(compile(ast.Module(body=[node], type_ignores=[]), "<paused-main-admission>", "exec"), namespace)
    assert namespace["dispatch_installs"] == []
    assert queue == [1, 2, 3] and fairness == {"cursor": 7}
    store.assert_not_called()
    assert not store.mock_calls


def test_lifecycle_monitor_continues_during_pause(source_tree, tmp_path):
    pause = tmp_path / "scheduler.pause"
    pause.touch()
    stop = ClockEvent(lambda event: setattr(event, "stopped", event.count == 4))
    monitor = Mock()
    worker(source_tree, "_lifecycle_monitor_scheduler", dict(
        control_stop_event=stop, _test_stop_event=None, lifecycle_monitor_wakeup=stop,
        config=SimpleNamespace(scheduler_pause_flag_path=str(pause), dispatch_interval_sec=1),
        _monitor_authoritative_runtime=monitor,
    ))()
    assert monitor.call_count == 4
    assert pause.exists()


def test_refused_wall_clock_admission_has_durable_bounded_retry_and_no_anchor_drift(tmp_path):
    store = daemon.TaskStore(str(tmp_path / "state.db"))
    available = [False]
    attempt = Mock(side_effect=lambda *args: {"status": "launched"} if available[0]
                   else {"status": "deferred", "reason": "admission_unavailable"})
    ready = Mock(return_value={"status": "launched"})
    specs = [TimeTaskSpec("blocked", 60, True, attempt), TimeTaskSpec("independent", 60, True, ready)]
    dispatcher = WallClockDispatcher(store)
    assert len(dispatcher.tick(specs, now_ts=600)) == 2
    for now in [601, 602, 603, 604]:
        # Reconstructing the dispatcher simulates restart. State is durable.
        assert WallClockDispatcher(store).tick(specs, now_ts=now) == []
    assert attempt.call_count == ready.call_count == 1
    saved = store.get_runtime_sync(state_key("blocked"))
    assert saved["next_due"] == saved["anchor_at"] == 600
    assert saved["admission_retry_at"] == 605
    available[0] = True
    assert WallClockDispatcher(store).tick(specs, now_ts=605)[0]["status"] == "launched"
    saved = store.get_runtime_sync(state_key("blocked"))
    assert saved["next_due"] == 660 and saved["dispatch_count"] == 1
    assert "admission_retry_at" not in saved
    assert attempt.call_count == 2 and ready.call_count == 1


def test_pause_check_error_is_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon, "scheduler_pause_path", Mock(side_effect=OSError("unavailable")))
    assert daemon._scheduler_maintenance_paused(SimpleNamespace())
