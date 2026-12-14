from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import subprocess
import sys

import pytest
from mcd_agent import daemon
from mcd_agent.maintenance_mode import (
    instance_maintenance, instance_dispatch_fence, InstanceMaintenanceError,
    _instance_maintenance_paths,
)


@pytest.fixture
def scope(tmp_path):
    cfg=SimpleNamespace(scheduler_pause_flag_path=str(tmp_path/'state/scheduler.pause'))
    roots=[tmp_path/'selected',tmp_path/'neighbor']
    for root in roots: root.mkdir()
    return cfg,[SimpleNamespace(instance_uid=str(n),root=str(root),primary_domain=f'{n}.fixture') for n,root in enumerate(roots)]


def test_focused_on_off_status_is_durable_idempotent_and_preserves_neighbors(scope):
    cfg,(selected,neighbor)=scope
    with patch('os.kill',side_effect=AssertionError('maintenance must never kill')):
        a=instance_maintenance(cfg,selected,action='on')
        assert a['active'] and a['paused'] and a['changed'] and a['scope']=='instance'
        assert a['root']==selected.root and a['instance_uid']==selected.instance_uid and a['domain']==selected.primary_domain
        assert not a['cron_stopped'] and not a['neighbors_affected']
        assert a['already_running_action']=='preserve' and a['durable_task_state']=='preserved'
        assert not instance_maintenance(cfg,selected,action='on')['changed']
        fresh=SimpleNamespace(scheduler_pause_flag_path=cfg.scheduler_pause_flag_path)
        assert instance_maintenance(fresh,selected)['active']
        assert not instance_maintenance(fresh,neighbor)['active']
        with instance_dispatch_fence(fresh,selected.root) as admitted: assert not admitted
        with instance_dispatch_fence(fresh,neighbor.root) as admitted: assert admitted
        assert instance_maintenance(cfg,selected,action='off')['changed']
        assert not instance_maintenance(cfg,selected,action='off')['changed']
        with instance_dispatch_fence(cfg,selected.root) as admitted: assert admitted
    assert not Path(cfg.scheduler_pause_flag_path).exists()


@pytest.mark.parametrize('kind',['segment','segment_priority','segment_super_priority','campaign_rebuild','campaign_update','campaign_trigger','campaign_native_fallback','import','plugins_apply','plugin_operation','job:plugin_operation','ordinary'])
def test_all_ordinary_scheduler_admissions_block_only_selected_root(scope,kind):
    cfg,(selected,neighbor)=scope
    instance_maintenance(cfg,selected,action='on')
    def launch(root):
        return daemon._submit_if_slot(config=cfg,store=object(),running={},root=root,task_type=kind,entity_id=None,args=['fixture'],timeout_sec=60,max_parallel_for_type=1)
    with patch.object(daemon,'_campaign_dispatch_begin',return_value=True),patch.object(daemon,'_campaign_dispatch_end'),patch.object(daemon,'_submit_if_slot_uncoordinated',return_value=True) as submit:
        assert not launch(selected.root)
        assert launch(neighbor.root)
        assert submit.call_count==1 and submit.call_args.kwargs['root']==neighbor.root
        instance_maintenance(cfg,selected,action='off')
        assert launch(selected.root)
        assert submit.call_count==2


def test_running_process_continues_during_focused_pause(scope):
    cfg,(selected,neighbor)=scope
    process=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)'],cwd=selected.root)
    try:
        instance_maintenance(cfg,selected,action='on')
        assert process.poll() is None
        with instance_dispatch_fence(cfg,neighbor.root) as admitted: assert admitted
        instance_maintenance(cfg,selected,action='off')
        assert process.poll() is None
    finally:
        process.terminate();process.wait(timeout=5)


@pytest.mark.parametrize('lane', ['ordinary', 'priority'])
def test_scheduler_waiting_for_runtime_queue_does_not_hold_instance_admission(scope, monkeypatch, lane):
    import threading
    cfg, (selected, neighbor) = scope
    waiting = threading.Event()
    queue_lock = threading.RLock()
    main_thread = threading.get_ident()

    class ObservedQueueLock:
        def __enter__(self):
            if threading.get_ident() != main_thread:
                waiting.set()
            return queue_lock.__enter__()

        def __exit__(self, *args):
            return queue_lock.__exit__(*args)

    monkeypatch.setattr(daemon, '_SCHEDULER_RUNTIME_LOCK', ObservedQueueLock())
    outcomes, errors = [], []
    def dispatch():
        try:
            if lane == 'ordinary':
                result = daemon._submit_if_slot(config=cfg, store=object(), running={},
                    root=selected.root, task_type='segment', entity_id=1, args=['fixture'],
                    timeout_sec=60, max_parallel_for_type=1)
            else:
                result = daemon._PriorityTaskExecutor().launch(cfg, root=selected.root,
                    task_type='segment_priority', entity_id=1, args=['fixture'],
                    interval_sec=1, max_parallel=1)
            outcomes.append(result)
        except Exception as exc:
            errors.append(exc)

    worker = threading.Thread(target=dispatch)
    try:
        with queue_lock:
            worker.start()
            assert waiting.wait(2), 'scheduler did not reach runtime queue'
            # Work for another root can hold the host queue. It must not
            # prevent this root's maintenance transition before any spawn.
            enabled = instance_maintenance(cfg, selected, action='on', operation_id='upgrade')
            assert enabled['active']
            assert not instance_maintenance(cfg, neighbor)['active']
    finally:
        worker.join(timeout=2)
    assert not worker.is_alive()
    assert errors == []
    assert outcomes == [False]  # Recheck the selected root after the queue wait.
    instance_maintenance(cfg, selected, action='off', expected_operation_id='upgrade')


def test_binding_and_corrupt_state_fail_closed_before_other_scope_changes(scope):
    cfg,(selected,neighbor)=scope
    with pytest.raises(InstanceMaintenanceError,match='binding_mismatch'):
        instance_maintenance(cfg,selected,action='on',expected_root=neighbor.root)
    assert not instance_maintenance(cfg,selected)['active']
    instance_maintenance(cfg,selected,action='on')
    state,_=_instance_maintenance_paths(cfg,selected.root)
    state.write_text('{broken')
    with instance_dispatch_fence(cfg,selected.root) as admitted: assert not admitted
    with instance_dispatch_fence(cfg,neighbor.root) as admitted: assert admitted


def test_sql_claim_is_blocked_without_rewriting_durable_state(scope):
    cfg,(selected,neighbor)=scope
    instance_maintenance(cfg,selected,action='on')
    class Store:
        def __init__(self): self.values={}
        def get_runtime_sync(self,key): return self.values.get(key)
        def put_runtime_sync(self,key,value): self.values[key]=value
    store=Store()
    options=dict(store=store,config=cfg,segment_id=1,owner='fixture',rule_kind='sql',now_ts=100)
    acquired,state=daemon._segment_sql_try_acquire(root=selected.root,**options)
    assert not acquired and state['reason']=='instance_maintenance_admission_blocked'
    assert store.values=={}
    acquired,state=daemon._segment_sql_try_acquire(root=neighbor.root,**options)
    assert acquired and state['status']=='running'


@pytest.mark.parametrize('service',['empty_leads_cleanup','page_hits_orphan_cleanup'])
def test_paused_cleanup_retains_due_item_and_neighbor_can_be_selected(scope,service):
    from collections import deque
    from datetime import datetime, timezone
    cfg,(selected,neighbor)=scope
    instance_maintenance(cfg,selected,action='on')
    class Store:
        def get_runtime_sync(self,key): return None
        def put_runtime_sync(self,*args): raise AssertionError('paused scope must not rewrite tasks')
    ring=deque([(selected.root,service),(neighbor.root,service)])
    chosen,wait=daemon._maintenance_cleanup_next_due_item(ring,Store(),{},now=100,config=cfg)
    assert chosen==(neighbor.root,service) and wait==0
    assert (selected.root,service) in ring
    runner=daemon._run_empty_leads_cleanup_ring_item if service=='empty_leads_cleanup' else daemon._run_page_hits_cleanup_ring_item
    extra={'empty_leads_cleanup_state_cache':{}} if service=='empty_leads_cleanup' else {}
    with patch.object(daemon,'MauticDB',side_effect=AssertionError('no DB mutation under pause')):
        assert runner(cfg,Store(),selected,ring,now=100,now_utc=datetime.fromtimestamp(100,timezone.utc),ring_position=0,**extra)=='deferred'


def test_focused_cli_on_off_status_and_host_flags_rejection(scope,monkeypatch,capsys):
    from mcd_agent import cli
    cfg,(selected,neighbor)=scope
    monkeypatch.setattr(cli,'load_config',lambda _:cfg)
    monkeypatch.setattr(cli,'maybe_notify_update',lambda _:(_ for _ in ()).throw(AssertionError('no update probe in focused CLI')))
    monkeypatch.setattr(cli,'InstanceInventory',lambda _:SimpleNamespace(list_instances=lambda:[selected,neighbor]))
    cfg.state_db_path=str(Path(cfg.scheduler_pause_flag_path).parent/'mcd.db')
    import json
    for action,active in [('on',True),('status',True),('off',False),('off',False)]:
        monkeypatch.setattr(sys,'argv',['mcd-cli','maintenance',action,'--instance-uid',selected.instance_uid,'--expected-root',selected.root,'--expected-domain',selected.primary_domain,'--json'])
        assert cli.main()==0
        value=json.loads(capsys.readouterr().out)
        assert value['active']==active and value['paused']==active
    monkeypatch.setattr(sys,'argv',['mcd-cli','maintenance','on','--instance-uid',selected.instance_uid,'--stop-cron','--json'])
    assert cli.main()==2
    assert json.loads(capsys.readouterr().out)['reason']=='instance_maintenance_host_flags_forbidden'


def test_focused_running_observation_counts_only_selected_and_never_resets(scope,monkeypatch):
    from mcd_agent import maintenance_mode as maintenance
    cfg,(selected,neighbor)=scope
    observed=([{'root':selected.root,'pid':1},{'root':neighbor.root,'pid':2}],[{'root':neighbor.root,'pid':3}])
    monkeypatch.setattr(maintenance,'observed_running_tasks',lambda *a,**kw:observed)
    class Store:
        def __init__(self,*args): pass
        def list_runtime_sync(self,prefix):return [('selected',{'root':selected.root,'status':'running'}),('neighbor',{'root':neighbor.root,'status':'running'})]
        def close(self): pass
    cfg.state_db_path='fixture'
    monkeypatch.setattr(daemon,'TaskStore',Store)
    value=maintenance.focused_running_observation(cfg,selected.root)
    assert value['running_observation_complete']
    assert value['running_tasks']=={'tracked':1,'external':0,'sql':1}
    assert not value['drained']
    monkeypatch.setattr(maintenance,'observed_running_tasks',lambda *a,**kw:(_ for _ in ()).throw(RuntimeError('DB/ps unavailable')))
    value=maintenance.focused_running_observation(cfg,selected.root)
    assert not value['running_observation_complete'] and not value['drained']
    assert value['observation_error']=='instance_maintenance_running_observation_unavailable'
