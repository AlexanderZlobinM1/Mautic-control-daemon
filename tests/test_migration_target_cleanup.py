import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcd_agent import instance_migrate as m
from mcd_agent import migration_target_cleanup as cleanup


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    web = tmp_path / 'www'
    target = web / 'fixture.example_00005' / 'public_html'
    target.mkdir(parents=True)
    neighbor = web / 'neighbor' / 'sentinel.txt'
    neighbor.parent.mkdir(); neighbor.write_bytes(b'neighbor preserved')
    monkeypatch.setattr(m, 'MIGRATION_ROOT', web)
    args = dict(operation_id='migration-run-0001', instance_uid='72ba7a6d-eea2-4c56-a7f8-103d6113f14e',
                instance_code='00005', target_root=str(target), domains_json='["fixture.example"]',
                target_db_name='db_00005', target_db_user='db_00005')
    marker = {'schema':'mcd-instance-migration-target-v1', 'state':'failed',
              'operation_id':args['operation_id'], 'instance_uid':args['instance_uid'],
              'instance_code':'00005', 'target_root':str(target), 'domains':['fixture.example'],
              'target_db_name':'db_00005','target_db_user':'db_00005','target_root_created':True,
              'database_created':True,'database_user_created_hosts':['localhost','127.0.0.1'],
              'database_user_preexisting_hosts':[]}
    path = m._migration_target_marker(target)
    path.write_text(json.dumps(marker))
    (target/'copied-file').write_text('new attempt data')
    state = {'db':True,'users':{'localhost','127.0.0.1'},'queries':[]}
    def sql(query, **kwargs):
        state['queries'].append(query)
        if query.startswith('SELECT Host'): return '\n'.join(sorted(state['users']))
        if query.startswith('SHOW GRANTS'): return 'GRANT USAGE ON *.* TO ignored\nGRANT ALL PRIVILEGES ON `db_00005`.* TO ignored'
        if query.startswith('DROP DATABASE'): state['db'] = False; return ''
        if query.startswith('DROP USER'):
            state['users'].discard('localhost' if "@'localhost'" in query else '127.0.0.1'); return ''
        raise AssertionError('unexpected SQL '+query)
    monkeypatch.setattr(m, '_mysql_exec', sql)
    monkeypatch.setattr(m, '_target_db_exists', lambda name: state['db'])
    monkeypatch.setattr(m, '_target_db_blocker_ids', lambda name: [])
    monkeypatch.setattr(cleanup, '_native_guards', lambda *a: False)
    cfg = SimpleNamespace(mcd_install_dir=str(tmp_path/'install'))
    return cfg,args,target,path,marker,state,neighbor


def destructive(state):
    return [q for q in state['queries'] if q.startswith(('DROP','KILL'))]


def test_exact_failed_attempt_cleanup_and_verified_replay(scenario):
    cfg,args,target,path,marker,state,neighbor = scenario
    result = cleanup.cleanup_migration_target(cfg, **args)
    assert result['ok'] and result['phase']=='target_cleaned'
    assert result['mutation_started'] and not result['partial_cleanup']
    assert result['before']=={'root_exists':True,'database_exists':True,'database_user_hosts':['127.0.0.1','localhost']}
    assert result['after']=={'root_exists':False,'database_exists':False,'database_user_hosts':[]}
    assert neighbor.read_bytes()==b'neighbor preserved'
    assert not target.exists()
    count = len(destructive(state))
    replay = cleanup.cleanup_migration_target(cfg, **args)
    assert replay['ok'] and replay['idempotent_replay'] and not replay['mutation_started']
    assert len(destructive(state))==count
    state['db']=True
    changed=cleanup.cleanup_migration_target(cfg, **args)
    assert not changed['ok'] and changed['error_code']=='target_cleanup_ownership_mismatch'
    assert len(destructive(state))==count


@pytest.mark.parametrize('field,value', [('operation_id','another-job-0001'),('instance_uid','different-uid'),
    ('instance_code','00006'),('domains',['different.example']),('target_db_name','neighbor_db'),
    ('target_db_user','neighbor_user'),('target_root','/var/www/different')])
def test_marker_tuple_mismatch_never_mutates(scenario, field, value):
    cfg,args,target,path,marker,state,_=scenario
    marker[field]=value;path.write_text(json.dumps(marker))
    result=cleanup.cleanup_migration_target(cfg,**args)
    assert not result['ok'] and result['error_code']=='target_cleanup_ownership_mismatch'
    assert result['mutation_started'] is False and not destructive(state) and target.exists()


@pytest.mark.parametrize('phase',['target_prepared','target_tls_verified','complete','finalized'])
def test_finalized_target_rejected_before_resource_access(scenario,phase):
    cfg,args,target,path,marker,state,_=scenario
    marker['phase']=phase;path.write_text(json.dumps(marker))
    result=cleanup.cleanup_migration_target(cfg,**args)
    assert result['error_code']=='target_cleanup_finalized' and not state['queries']
    assert target.exists() and not result['mutation_started']


def test_identity_only_old_marker_is_not_a_cleanup_claim(scenario):
    cfg,args,target,path,marker,state,_=scenario
    path.unlink()
    result=cleanup.cleanup_migration_target(cfg,**args)
    assert result['error_code']=='target_cleanup_ownership_missing' and not state['queries']
    assert target.exists()


@pytest.mark.parametrize('missing',['database_created','database_user_created_hosts'])
def test_missing_actual_creation_facts_fail_closed(scenario,missing):
    cfg,args,target,path,marker,state,_=scenario
    marker.pop(missing);path.write_text(json.dumps(marker))
    result=cleanup.cleanup_migration_target(cfg,**args)
    assert result['error_code']=='target_cleanup_ownership_unproven' and not destructive(state)
    assert target.exists() and not result['mutation_started']


@pytest.mark.parametrize('reason',['target_cleanup_active','target_cleanup_shared_database','target_cleanup_busy'])
def test_active_shared_or_running_target_is_untouched(scenario,monkeypatch,reason):
    cfg,args,target,path,marker,state,_=scenario
    def reject(*a):raise cleanup.CleanupRejected(reason)
    monkeypatch.setattr(cleanup,'_native_guards',reject)
    result=cleanup.cleanup_migration_target(cfg,**args)
    assert result['error_code']==reason and not destructive(state) and target.exists()


def test_preexisting_user_is_preserved(scenario):
    cfg,args,target,path,marker,state,_=scenario
    marker['database_user_preexisting_hosts']=marker.pop('database_user_created_hosts');path.write_text(json.dumps(marker))
    result=cleanup.cleanup_migration_target(cfg,**args)
    assert result['ok'] and result['cleanup']['user']=='preserved_preexisting'
    assert state['users']=={'localhost','127.0.0.1'}
    assert not any(q.startswith('DROP USER') for q in state['queries'])


def test_shared_user_is_preserved_without_touching_neighbor(scenario,monkeypatch):
    cfg,args,target,path,marker,state,neighbor=scenario
    monkeypatch.setattr(cleanup,'_native_guards',lambda *a:True)
    result=cleanup.cleanup_migration_target(cfg,**args)
    assert result['ok'] and result['cleanup']['user']=='preserved_shared'
    assert state['users']=={'localhost','127.0.0.1'} and neighbor.read_bytes()==b'neighbor preserved'


def test_partial_db_failure_records_actual_state_and_can_resume(scenario,monkeypatch):
    cfg,args,target,path,marker,state,_=scenario
    original=m._mysql_exec
    def partial(query,**kw):
        answer=original(query,**kw)
        if query.startswith('DROP DATABASE'):raise RuntimeError('transport lost after DB commit')
        return answer
    monkeypatch.setattr(m,'_mysql_exec',partial)
    result=cleanup.cleanup_migration_target(cfg,**args)
    assert not result['ok'] and result['partial_cleanup'] and result['mutation_started']
    assert result['after']['database_exists'] is False and result['after']['root_exists'] is True
    monkeypatch.setattr(m,'_mysql_exec',original)
    resumed=cleanup.cleanup_migration_target(cfg,**args)
    assert resumed['ok'] and not resumed['idempotent_replay'] and not target.exists()


def test_missing_root_without_terminal_receipt_does_not_authorize_db_cleanup(scenario):
    import shutil
    cfg,args,target,path,marker,state,_=scenario
    shutil.rmtree(target)
    result=cleanup.cleanup_migration_target(cfg,**args)
    assert result['error_code']=='target_cleanup_ownership_missing' and not state['queries']


def test_receiver_marker_not_created_by_job_is_rejected(scenario):
    cfg,args,target,path,marker,state,_=scenario
    marker['target_root_created']=False;path.write_text(json.dumps(marker))
    result=cleanup.cleanup_migration_target(cfg,**args)
    assert result['error_code']=='target_cleanup_ownership_unproven' and not destructive(state)


def test_actual_receiver_with_copied_identity_profile_can_cleanup_failed_import(scenario,monkeypatch):
    from tests.test_migration_target_operation import archive_with_marker
    cfg,args,target,path,marker,state,neighbor=scenario
    # Native tar receiver creates the exact job claim; importer alone adds actual creation facts.
    import shutil
    shutil.rmtree(target)
    received=m.receive_target_files(input_stream=archive_with_marker(),**args)
    assert received['ok']
    assert (target/'.mcd-instance-identity.json').is_file()
    assert (target/'.mcd/state/instance-state.json').is_file()
    claim=json.loads(path.read_text())
    claim.update(state='failed',phase='importing',database_created=True,
                 database_user_created_hosts=['localhost','127.0.0.1'],database_user_preexisting_hosts=[])
    path.write_text(json.dumps(claim))
    result=cleanup.cleanup_migration_target(cfg,**args)
    assert result['ok'] and not target.exists()
    assert neighbor.read_bytes()==b'neighbor preserved'
    assert not state['db'] and not state['users']
