import json
from pathlib import Path
from types import SimpleNamespace
import time

import pytest
from mcd_agent.inventory import InstanceInventory
from mcd_agent import instance_inventory_reconcile as reconcile
from mcd_agent.instance_identity import remove_retired_instance_record

UID='adea3633-a71f-4a5b-98f5-719484835574'
DOMAIN='selected.example.invalid'


def register(cfg, root, uid=DOMAIN, *, source='artifact'):
    with InstanceInventory(cfg.state_db_path) as inventory:
        inventory.add_or_update_manual(name=DOMAIN,root=str(root),console_path=str(root/'bin/console'),local_php_path=None,
            mautic_major=7,db_host=None,db_port=None,db_name=None,db_user=None,db_password=None,db_table_prefix=None,
            instance_uid=uid)
        inventory.conn.execute('UPDATE instances SET source=?,primary_domain=?,domains_json=? WHERE root=?',
            (source,DOMAIN,json.dumps([DOMAIN]),str(root)))
        inventory.conn.commit()


@pytest.fixture
def setup(tmp_path,monkeypatch):
    monkeypatch.setattr(reconcile.socket,'gethostname',lambda:'fixture')
    cfg=SimpleNamespace(state_db_path=str(tmp_path/'state.sqlite'))
    selected=tmp_path/'selected';neighbor=tmp_path/'neighbor'
    selected.mkdir();neighbor.mkdir()
    register(cfg,selected);register(cfg,neighbor,'neighbor.example.invalid',source='manual')
    pushes=[]
    def push(*args,**kwargs):
        with InstanceInventory(cfg.state_db_path) as inventory:pushes.append([i.root for i in inventory.list_all_instances()])
        return True,''
    monkeypatch.setattr('mcd_agent.state_push.push_state_now',push)
    return cfg,selected,neighbor,pushes


def receipt(root, **changes):
    value={'schema':'mcc-mautic-delete-terminal-receipt-v1','operation':'delete','mode':'apply','status':'succeeded',
           'exit_code':0,'run_id':'delete-job','mutation_started':True,
           'scope':{'instance_uid':UID,'root':str(root),'domain':DOMAIN,'host_name':'fixture','host_address':'127.0.0.1'},
           'deleted_folder':{'path':str(root),'decision':'deleted'}}
    value.update(changes);return value


def journal(cfg,terminal,*,timestamp=None,before=None):
    result={'status':'succeeded','terminal_receipt':terminal}
    if before is not None:result['_inventory_before']=before
    payload={'phase':'terminal','binding_sha256':'a'*64,'result':result}
    with InstanceInventory(cfg.state_db_path) as inventory:
        inventory.conn.execute('CREATE TABLE IF NOT EXISTS runtime_sync(key TEXT PRIMARY KEY,payload_json TEXT,updated_at REAL)')
        inventory.conn.execute('INSERT OR REPLACE INTO runtime_sync VALUES(?,?,?)',
            ('scenario_command:fixture',json.dumps(payload),timestamp if timestamp is not None else time.time()))
        inventory.conn.commit()


def roots(cfg):
    with InstanceInventory(cfg.state_db_path) as inventory:return {i.root:i.instance_uid for i in inventory.list_all_instances()}


def test_verified_delete_removes_domain_alias_and_normal_snapshot_stays_clean(setup):
    cfg,selected,neighbor,pushes=setup
    before=reconcile.capture_inventory(cfg);selected.rmdir()
    result=reconcile.reconcile_deleted_root(cfg,before=before,root=str(selected),instance_uid=UID,domain=DOMAIN)
    assert result['status']=='ok' and result['removed']==1
    assert roots(cfg)=={str(neighbor):'neighbor.example.invalid'}
    assert pushes==[[str(neighbor)]]
    assert not list(selected.parent.glob('*tombstone*'))
    again=reconcile.reconcile_deleted_root(cfg,before=before,root=str(selected),instance_uid=UID,domain=DOMAIN)
    assert again['removed']==0 and roots(cfg)=={str(neighbor):'neighbor.example.invalid'}


def test_post_delete_push_failure_does_not_restore_deleted_inventory(setup,monkeypatch):
    cfg,selected,neighbor,pushes=setup
    before=reconcile.capture_inventory(cfg);selected.rmdir()
    monkeypatch.setattr('mcd_agent.state_push.push_state_now',lambda *a,**kw:(False,'network unavailable'))
    result=reconcile.reconcile_deleted_root(cfg,before=before,root=str(selected),instance_uid=UID,domain=DOMAIN)
    assert result['status']=='pending' and result['removed']==1 and str(selected) not in roots(cfg)


@pytest.mark.parametrize('replacement',['same_uid','other_uid','root_present'])
def test_replacement_generation_and_live_root_never_removed(setup,replacement):
    cfg,selected,neighbor,pushes=setup
    before=reconcile.capture_inventory(cfg)
    if replacement!='root_present':
        selected.rmdir()
        with InstanceInventory(cfg.state_db_path) as inventory:
            inventory.conn.execute('UPDATE instances SET instance_uid=?,updated_at=updated_at+1 WHERE root=?',
                (DOMAIN if replacement=='same_uid' else '92a6e787-b59d-43bb-899c-e3e9fc7f8594',str(selected)))
            inventory.conn.commit()
    result=reconcile.reconcile_deleted_root(cfg,before=before,root=str(selected),instance_uid=UID,domain=DOMAIN)
    assert result['status']=='pending' and str(selected) in roots(cfg) and not pushes


@pytest.mark.parametrize('terminal_change',[{'mode':'preflight'},{'status':'failed'}, {'exit_code':True},
    {'deleted_folder':{'decision':'verified_only'}},{'schema':'different'}])
def test_non_deletion_terminal_cannot_invalidate_inventory(setup,terminal_change):
    cfg,selected,neighbor,pushes=setup
    selected.rmdir();journal(cfg,receipt(selected,**terminal_change))
    assert reconcile.reconcile_recorded_deletions(cfg)['removed']==0
    assert str(selected) in roots(cfg) and not pushes


def test_ordinary_projection_uses_existing_old_verified_receipt_without_resource_retry(setup):
    cfg,selected,neighbor,pushes=setup
    selected.rmdir();journal(cfg,receipt(selected))
    result=reconcile.reconcile_recorded_deletions(cfg)
    assert result['removed']==1 and result['observed']==1
    assert roots(cfg)=={str(neighbor):'neighbor.example.invalid'} and not pushes
    assert reconcile.reconcile_recorded_deletions(cfg)['removed']==0


def test_old_receipt_does_not_remove_new_registration_even_when_folder_is_missing(setup):
    cfg,selected,neighbor,pushes=setup
    terminal_time=time.time();selected.rmdir();journal(cfg,receipt(selected),timestamp=terminal_time)
    with InstanceInventory(cfg.state_db_path) as inventory:
        inventory.conn.execute('UPDATE instances SET updated_at=? WHERE root=?',(terminal_time+1,str(selected)));inventory.conn.commit()
    result=reconcile.reconcile_recorded_deletions(cfg)
    assert result['removed']==0 and str(selected) in roots(cfg)


def test_successful_delete_removes_exact_legacy_artifact_package_metadata(tmp_path):
    root = tmp_path/'agromanija'/'public_html'
    root.parent.mkdir()
    metadata = root.parent/'.mcd'
    metadata.mkdir()
    (metadata/'instance-state.json').write_text(json.dumps({
        'schema': 'mcd-instance-fallback-v1', 'role': 'migration_artifact',
        'instance_uid': UID, 'instance_code': '00007',
        'canonical_domain': DOMAIN, 'install_type': 'composer',
        'local': {'root': str(root)}, 'active': {'root': '/var/www/active/public_html'},
    }))
    result = remove_retired_instance_record(str(root), instance_uid=UID, primary_domain=DOMAIN)
    assert result['status'] == 'succeeded' and result['removed'] is True
    assert not root.parent.exists()


def test_delete_preserves_unrelated_sibling_files_with_legacy_metadata(tmp_path):
    root = tmp_path/'agromanija'/'public_html'
    root.parent.mkdir()
    metadata = root.parent/'.mcd'
    metadata.mkdir()
    (metadata/'instance-state.json').write_text(json.dumps({
        'schema': 'mcd-instance-fallback-v1', 'role': 'migration_artifact',
        'instance_uid': UID, 'canonical_domain': DOMAIN,
        'local': {'root': str(root)},
    }))
    (root.parent/'keep.txt').write_text('neighbor data')
    result = remove_retired_instance_record(str(root), instance_uid=UID, primary_domain=DOMAIN)
    assert result['status'] == 'succeeded'
    assert root.parent.exists() and (root.parent/'keep.txt').exists()


def execute_fixture(monkeypatch,cfg,selected,terminal,*,delete_root=True):
    from mcd_agent import scenario_command_runtime as runtime
    record={'rules':{'module':{'id':'mautic-delete'},'receipt':{'schema':'mcc-mautic-delete-terminal-receipt-v1'},
        'execution':{'operation_id':'command.inputs.run_id'},'argv_translation':{'executable':{'sha256':'a'*64}}},
        'scenario_id':'mautic-delete','scenario_revision':'1.0.12','rules_sha256':'b'*64,'catalog_sha256':'c'*64,'bundle_manifest_sha256':'d'*64}
    value={'instance_uid':UID,'host_address':'127.0.0.1','run_id':'delete-job'}
    calls=[]
    monkeypatch.setattr(runtime,'load_local_command_rules',lambda *a,**kw:[record])
    monkeypatch.setattr(runtime,'capability_id',lambda rules:'mautic_delete')
    monkeypatch.setattr(runtime,'command_identity',lambda rules:['mautic-delete','apply'])
    monkeypatch.setattr(runtime,'validate_command_inputs',lambda *a:value)
    def run(*a,**kw):
        calls.append(True)
        if delete_root:selected.rmdir()
        return {'status':'succeeded','terminal_receipt':terminal}
    monkeypatch.setattr(runtime,'_execute_record',run)
    job={'command':{'command_id':'apply'},'capability':{'capability_id':'mautic_delete'},'input':value}
    return runtime,job,calls


def test_generic_execution_journals_prestate_and_replay_only_reconciles(setup,monkeypatch):
    cfg,selected,neighbor,pushes=setup
    runtime,job,calls=execute_fixture(monkeypatch,cfg,selected,receipt(selected))
    result=runtime.execute(job,config=cfg)
    assert result['status']=='succeeded' and result['reconciliation']['removed']==1
    assert '_inventory_before' not in result and len(calls)==1
    replay=runtime.execute(job,config=cfg)
    assert replay['no_replay'] is True and len(calls)==1 and replay['reconciliation']['removed']==0
    assert roots(cfg)=={str(neighbor):'neighbor.example.invalid'}


def test_successful_already_absent_without_mutation_still_reconciles(setup,monkeypatch):
    cfg,selected,neighbor,pushes=setup;selected.rmdir()
    terminal=receipt(selected,mutation_started=False,deleted_folder={'path':str(selected),'decision':'already_absent'})
    runtime,job,calls=execute_fixture(monkeypatch,cfg,selected,terminal,delete_root=False)
    assert runtime.execute(job,config=cfg)['reconciliation']['removed']==1


def test_outer_state_push_refreshes_snapshot_after_control_job_deleted_root(setup,monkeypatch):
    from mcd_agent import state_push
    cfg,selected,neighbor,pushes=setup
    with InstanceInventory(cfg.state_db_path) as inventory:old=inventory.list_all_instances()
    old.sort(key=lambda item:item.root != str(selected))
    monkeypatch.setattr(state_push,'resolve_agent_identity',lambda cfg:{})
    monkeypatch.setattr(state_push,'state_identity_payload',lambda cfg:{'agent_id':'fixture','host_fingerprint':'fixture'})
    monkeypatch.setattr(state_push,'ControlStore',lambda *a:object())
    monkeypatch.setattr(state_push,'collect_inventory',lambda **kw:{})
    pusher=state_push.MCCStatePusher.__new__(state_push.MCCStatePusher);pusher.cfg=cfg
    def completed_control(_store):selected.rmdir();journal(cfg,receipt(selected))
    pusher._execute_pending_control_jobs=completed_control
    visited=[]
    class ReachedInventory(Exception):pass
    def observe(root):visited.append(root);raise ReachedInventory
    monkeypatch.setattr(state_push,'pending_migration_target',observe)
    with pytest.raises(ReachedInventory):
        pusher.build_payload(installs=old,profile_name='tiny',now_ts=time.time())
    assert visited==[str(neighbor)] and str(selected) not in roots(cfg)
