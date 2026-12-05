from unittest.mock import patch
from types import SimpleNamespace
import pytest
from mcd_agent import daemon

@pytest.mark.parametrize('count,logical,expected',[(4,[],[6]),(1,[],[]),(1,[6],[6])])
def test_active_guard_recomputes_each_reason_without_changing_queue(count,logical,expected):
    root='/fixture'; cycle={'cycle_id':'generation','status':'active','items':[6],'done':[1],'running':[]}
    context={'cycle_id':'generation','blocked_ids':[6],'parents_by_child':{'6':[1]},'scheduler_pause':False}
    values={daemon._segment_cycle_key(root):cycle,daemon._segment_dispatch_context_key(root):context}
    store=SimpleNamespace(get_runtime_sync=values.get,put_runtime_sync=lambda k,v:values.update({k:v}),recent_task_problem_counts=lambda **kw:{6:count})
    snapshot={'status':'ok','blocked_segment_ids':logical,'issues':[]}
    assert daemon._refresh_active_segment_blockers(store,root,'generation',snapshot) is not None
    assert values[daemon._segment_dispatch_context_key(root)]['blocked_ids']==expected
    assert values[daemon._segment_cycle_key(root)]==cycle
    assert values[daemon._segment_dispatch_context_key(root)]['parents_by_child']=={'6':[1]}
    saved=dict(values[daemon._segment_dispatch_context_key(root)])
    assert daemon._refresh_active_segment_blockers(store,root,'old',snapshot) is None
    assert daemon._refresh_active_segment_blockers(store,root,'generation',{'status':'error'}) is None
    assert values[daemon._segment_dispatch_context_key(root)]==saved
    # Exercise the actual active observer so recovery cannot be stranded in a
    # legacy/new-cycle-only planning path again.
    import ast
    import inspect
    node = next(n for n in ast.walk(ast.parse(inspect.getsource(daemon)))
                if isinstance(n, ast.FunctionDef) and n.name == "_observe_root")
    namespace = dict(vars(daemon))
    namespace.update(
        config=SimpleNamespace(), store=store, running={},
        segment_failure_blocked_sets={}, segment_logical_issue_blocked_sets={},
        MauticDB=lambda _: SimpleNamespace(fetch_rows=lambda *a, **kw: []),
        scan_install_logical_issues=lambda *a, **kw: snapshot,
        _ensure_import_pending_cutoff_utc=lambda *a: "2020-01-01 00:00:00",
        cluster_route_allows=lambda *a: False,
    )
    exec(compile(ast.Module(body=[node],type_ignores=[]),"<active-observer>","exec"),namespace)
    namespace["_observe_root"](SimpleNamespace(root=root,db=object()),1.0)
    assert namespace["segment_failure_blocked_sets"][root] == ({6} if count>=3 else set())
    assert namespace["segment_logical_issue_blocked_sets"][root] == set(logical)
