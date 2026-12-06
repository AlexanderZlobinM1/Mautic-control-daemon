import ast
import inspect
from types import SimpleNamespace
from unittest.mock import Mock
import threading

import pytest

from mcd_agent import daemon


def _observer_submission():
    observer = next(n for n in ast.walk(ast.parse(inspect.getsource(daemon)))
                    if isinstance(n, ast.FunctionDef) and n.name == "_active_cycle_observation_worker")
    return next(n for n in observer.body[-1].body
                if isinstance(n, ast.For) and isinstance(n.iter, ast.Call)
                and isinstance(n.iter.func, ast.Name) and n.iter.func.id == "_scheduler_runnable_installs")


@pytest.mark.parametrize("completion", [(True, None), (False, "mautic_failed"), (True, "zero_changes")])
def test_terminal_completion_wakes_next_plan_without_minute_or_duplicate(completion, tmp_path):
    state = {"status": "active", "cycle_id": "first", "updated_at": 120.0}
    inst = SimpleNamespace(root="/sandbox/instance", db=object())
    store = SimpleNamespace(get_runtime_sync=lambda _: state)
    planner = Mock()
    last_submitted = {inst.root: 120.0}
    futures = {}
    namespace = dict(vars(daemon))
    namespace.update(
        store=store, installs=[inst], futures={}, plan_futures=futures,
        config=SimpleNamespace(scheduler_pause_flag_path=str(tmp_path / "scheduler.pause")),
        plan_last_submitted=last_submitted, plan_executor=planner,
        _plan_terminal_root=lambda _: None, _scheduler_runnable_installs=lambda items: items,
        now_observer=121.5, open_plan_tick=False, current_plan_tick=120.0, open_observer_tick=False,
    )
    submission = compile(ast.Module(body=[_observer_submission()], type_ignores=[]), "<observer-submission>", "exec")
    exec(submission, namespace)
    planner.submit.assert_not_called()

    # The actual callback must commit terminal state before waking both lanes.
    refill = threading.Event()
    next_plan = threading.Event()
    main = threading.Event()
    def commit(*args):
        state.update(status="terminal", updated_at=121.25)
    callback = next(n for n in ast.walk(ast.parse(inspect.getsource(daemon)))
                    if isinstance(n, ast.FunctionDef) and n.name == "_segment_terminal_callback")
    env = dict(vars(daemon))
    env.update(store=store, segment_dispatch_wakeup=main, ordinary_refill_wakeup=refill,
               ordinary_plan_wakeup=next_plan, _segment_terminal_and_wake=commit)
    exec(compile(ast.Module(body=[callback], type_ignores=[]), "<terminal-callback>", "exec"), env)
    env["_segment_terminal_callback"](SimpleNamespace(), *completion)
    assert refill.is_set() and next_plan.is_set()
    exec(submission, namespace)
    planner.submit.assert_called_once_with(namespace["_plan_terminal_root"], inst)
    assert last_submitted[inst.root] == 121.5

    # Empty/blocked/failed planning cannot repeatedly spin on the same terminal
    # state. A subsequent minute still permits discovery of newly ready work.
    futures.clear()
    namespace["now_observer"] = 122.0
    exec(submission, namespace)
    assert planner.submit.call_count == 1
    namespace.update(now_observer=180.0, current_plan_tick=180.0, open_plan_tick=True)
    exec(submission, namespace)
    assert planner.submit.call_count == 2

    # A new completion in this same minute immediately admits the next plan.
    futures.clear()
    state.update(cycle_id="second", updated_at=181.0)
    namespace.update(now_observer=181.1, open_plan_tick=False)
    exec(submission, namespace)
    assert planner.submit.call_count == 3

    # Maintenance holds the next admission without consuming its completion.
    futures.clear()
    state.update(cycle_id="third", updated_at=182.0)
    namespace["now_observer"] = 182.1
    pause = tmp_path / "scheduler.pause"
    pause.touch()
    exec(submission, namespace)
    assert planner.submit.call_count == 3
    pause.unlink()
    exec(submission, namespace)
    assert planner.submit.call_count == 4
