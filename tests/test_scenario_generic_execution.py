from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from mcd_agent import scenario_command_runtime as runtime
from mcd_agent.scenario_rules import load_local_command_rules
from test_scenario_rules import _rules


def _bundle(tmp_path, monkeypatch, schema="mcd-self-hosted-terminal-receipt-v2", mutation_started=False):
    cfg = SimpleNamespace(state_db_path=str(tmp_path / 'state.db'), mcd_install_dir=str(tmp_path / 'mcd'), command_timeout_sec=3)
    root = tmp_path / 'instance'
    root.mkdir()
    count = tmp_path / 'count'
    directory = Path(cfg.mcd_install_dir) / 'runtime/scenario/sample/1.0.0'
    directory.mkdir(parents=True)
    script = ('#!' + sys.executable + '\n' + '''import argparse,json,pathlib,time
p=argparse.ArgumentParser()
for name in ('root','expected-root','operation-id','label','count','mode'):
 p.add_argument('--'+name,required=True)
a=p.parse_args()
r={'schema':'mcd-self-hosted-terminal-receipt-v2','status':'succeeded','scope':{'root':a.root,'label':a.label},'mutation_started':False}
if a.expected_root != a.root:
 r.update(status='failed',error_code='scope_mismatch',failed_stage='preflight')
 print(json.dumps(r)); raise SystemExit(2)
c=pathlib.Path(a.count); c.write_text(str(int(c.read_text())+1) if c.exists() else '1')
if a.mode=='timeout': time.sleep(60)
if a.mode=='replace': pathlib.Path(a.root).rename(a.root+'.replaced')
if a.mode=='fail': r.update(status='failed',error_code='bounded_failure',failed_stage='execution')
print(json.dumps(r)); raise SystemExit(0 if r['status']=='succeeded' else 2)
''').encode()
    script=script.replace(b'mcd-self-hosted-terminal-receipt-v2',schema.encode())
    if mutation_started: script=script.replace(b"'mutation_started':False",b"'mutation_started':True")
    (directory / 'scenario.py').write_bytes(script)
    (directory / 'scenario.py').chmod(0o700)
    rules = deepcopy(_rules())
    rules['receipt']['schema']=schema
    rules['command']['tokens'] = ['sample', 'invoke']
    rules['command']['inputs']['required'] = [dict(name=n, flag='--'+n.replace('_','-'), type='path' if n in {'expected_root','count'} else 'string') for n in ('instance_uid','operation_id','label','expected_root','count','mode')]
    rules['command']['inputs']['optional'] = []
    rules['context']['bindings'] = {'application_root':'selected_instance.application_root', **{n:'command.inputs.'+n for n in ('operation_id','label','expected_root','count','mode')}}
    rules['argv_translation']['executable'] = dict(path='scenario.py',sha256=hashlib.sha256(script).hexdigest(),size=len(script),executable=True)
    rules['argv_translation']['required'] = [dict(flag='--root',type='path',**{'from':'context.application_root'},authority='mcd_context')] + [dict(flag='--'+n.replace('_','-'),type='path' if n in {'expected_root','count'} else 'string',**{'from':'context.'+n},authority='mcd_context') for n in ('operation_id','label','expected_root','count','mode')]
    rules['execution'] = dict(replay_policy='never',operation_id='command.inputs.operation_id')
    raw = json.dumps(rules).encode(); (directory/'rules.json').write_bytes(raw)
    reference = dict(file='rules.json',sha256=hashlib.sha256(raw).hexdigest(),size=len(raw))
    files = [dict(path='scenario.py',sha256=hashlib.sha256(script).hexdigest(),size=len(script),executable=True),dict(path='rules.json',sha256=hashlib.sha256(raw).hexdigest(),size=len(raw))]
    standalone = dict(schema='mcc-standalone-scenario-manifest-v1',publication={'status':'published'},entrypoint=files[0],files=files)
    (directory/'standalone-manifest.json').write_text(json.dumps(standalone))
    (directory/'manifest.json').write_text(json.dumps(dict(schema='mcc-mcd-scenario-manifest-v1',version='1.0.0',command_rules=reference,scenario_catalog='standalone-manifest.json')))
    providers = dict(application_root=str(root),instance_uid='instance-1')
    monkeypatch.setattr(runtime,'provide',lambda *a,**k:dict(providers))
    job = dict(job_id='request-1',command={'command_id':'invoke'},capability={'capability_id':'sample_scenario'},input=dict(instance_uid='instance-1',operation_id='request-1',label='  метка; $(false) \\ x  ',expected_root=str(root),count=str(count),mode='success'))
    return cfg,directory,root,count,job


def test_generic_no_target_or_patch_catalog_executes_same_artifact_direct_and_managed(tmp_path,monkeypatch):
    cfg,directory,root,count,job = _bundle(tmp_path,monkeypatch)
    records = load_local_command_rules(cfg)
    assert len(records)==1
    from mcd_agent.cli import _build_parser
    parser = _build_parser(records)
    assert parser.parse_args(['sample','invoke',*[s for k,v in job['input'].items() for s in ('--'+k.replace('_','-'),v)]])._dynamic_scenario_command
    direct = subprocess.run([str(directory/'scenario.py'),'--root',str(root),*[s for k,v in job['input'].items() if k!='instance_uid' for s in ('--'+k.replace('_','-'),v)]],capture_output=True,check=True)
    result = runtime.execute(job,config=cfg)
    assert result['status']=='succeeded',result
    assert result['scenario']['id']=='sample-scenario'
    assert result['scenario']['revision']=='1.0.0'
    assert result['terminal_receipt']==json.loads(direct.stdout)
    assert count.read_text()=='2'
    assert 'resolved_target' not in result
    monkeypatch.setattr(runtime,'provide',lambda *a,**k:pytest.fail('terminal replay must not rediscover removed root'))
    again = runtime.execute(job,config=cfg)
    assert again['no_replay'] and again['terminal_receipt']==result['terminal_receipt']
    assert count.read_text()=='2'


def test_scope_failure_preserves_terminal_preflight_receipt_and_never_runs_again(tmp_path,monkeypatch):
    cfg,directory,root,count,job = _bundle(tmp_path,monkeypatch)
    job['input']['expected_root']=str(tmp_path/'other')
    result=runtime.execute(job,config=cfg)
    assert result['status']=='failed' and result['terminal_receipt']['error_code']=='scope_mismatch'
    assert result['terminal_receipt']['scope']['root']==str(root)
    assert result['terminal_receipt']['mutation_started'] is False
    assert not count.exists()
    assert runtime.execute(job,config=cfg)['no_replay']


def test_terminal_replay_survives_selected_root_replacement_and_rejects_input_drift(tmp_path,monkeypatch):
    cfg,directory,root,count,job = _bundle(tmp_path,monkeypatch)
    job['input']['mode']='replace'
    assert runtime.execute(job,config=cfg)['status']=='succeeded'
    assert not root.exists()
    monkeypatch.setattr(runtime,'provide',lambda *a,**k:pytest.fail('must return durable terminal before context'))
    assert runtime.execute(job,config=cfg)['status']=='succeeded'
    job['input']['label']='changed'
    assert runtime.execute(job,config=cfg)['reason']=='scenario_operation_binding_mismatch'
    assert count.read_text()=='1'


def test_interrupted_started_marker_is_never_replayed_after_reopen(tmp_path,monkeypatch):
    cfg,directory,root,count,job = _bundle(tmp_path,monkeypatch)
    record=load_local_command_rules(cfg)[0]
    def crash():
        raise KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        runtime._run_once(cfg,record,job['input'],crash)
    result=runtime._run_once(cfg,record,job['input'],lambda:pytest.fail('replayed interrupted operation'))
    assert result['reason']=='scenario_operation_outcome_unknown' and result['no_replay']


def test_concurrent_delivery_starts_external_executable_once(tmp_path,monkeypatch):
    cfg,directory,root,count,job = _bundle(tmp_path,monkeypatch)
    with ThreadPoolExecutor(2) as pool:
        results=list(pool.map(lambda _:runtime.execute(job,config=cfg),range(2)))
    assert any(r['status']=='succeeded' for r in results),results
    assert count.read_text()=='1'
    assert all(r['status']=='succeeded' or r.get('reason')=='scenario_operation_outcome_unknown' for r in results)


@pytest.mark.parametrize('tamper',['script','rules','unpublished'])
def test_invalid_publication_never_registers_or_executes(tmp_path,monkeypatch,tamper):
    cfg,directory,root,count,job=_bundle(tmp_path,monkeypatch)
    if tamper=='script': (directory/'scenario.py').write_text('# tampered')
    elif tamper=='rules': (directory/'rules.json').write_text('{}')
    else:
        p=directory/'standalone-manifest.json'; doc=json.loads(p.read_text());doc['publication']['status']='draft';p.write_text(json.dumps(doc))
    assert load_local_command_rules(cfg)==[]
    assert runtime.execute(job,config=cfg)['reason']=='scenario_command_not_registered'
    assert not count.exists()


def test_timeout_records_failure_and_does_not_relaunch(tmp_path,monkeypatch):
    cfg,directory,root,count,job=_bundle(tmp_path,monkeypatch)
    cfg.command_timeout_sec=1;job['input']['mode']='timeout'
    result=runtime.execute(job,config=cfg)
    assert result['status']=='failed'
    assert runtime.execute(job,config=cfg)['no_replay']
    assert count.read_text()=='1'


def test_target_provider_is_opt_in_and_preserves_existing_forward_selector(tmp_path,monkeypatch):
    cfg,directory,root,count,job=_bundle(tmp_path,monkeypatch)
    record=load_local_command_rules(cfg)[0]
    record['rules']['context']['bindings']['target_version']='target_resolver.latest_compatible_target'
    monkeypatch.setattr(runtime,'load_local_command_rules',lambda _: [record])
    monkeypatch.setattr(runtime,'provide',lambda *a,**k:dict(application_root=str(root),source_version='7.2.2',install_type='composer'))
    monkeypatch.setattr(runtime,'_materialize',lambda _:pytest.fail('no eligible target must not materialize'))
    result=runtime.execute(job,config=cfg)
    assert result['status']=='no_update_available'
    assert result['current_version']=='7.2.2'
    assert not count.exists()


def test_selected_context_exposes_only_requested_requirements_and_current_identity(tmp_path,monkeypatch):
    from mcd_agent.scenario_context import provide
    from mcd_agent import inventory,mautic_version_cache,host_identity
    install=SimpleNamespace(instance_uid='instance-1@old-host',root=str(tmp_path),name='sample',primary_domain='sample.invalid',install_type='zip')
    class Inventory:
        def __init__(self,*a,**kwargs): pass
        def list_instances(self): return [install]
        def close(self): pass
    monkeypatch.setattr(inventory,'InstanceInventory',Inventory)
    monkeypatch.setattr(mautic_version_cache,'read_mautic_version_evidence_read_only',lambda _: {})
    monkeypatch.setattr(host_identity,'resolve_agent_identity',lambda _: dict(effective_hostname='bound-host',local_hostname='observed-host'))
    cfg=SimpleNamespace(state_db_path=str(tmp_path/'state.db'))
    result=provide(cfg,'instance-1',required_fields={'application_root','primary_domain','host_name'})
    assert result['primary_domain']=='sample.invalid'
    assert result['host_name']=='bound-host' and result['local_hostname']=='observed-host'
    assert result['instance_uid']=='instance-1' and result['application_root']==str(tmp_path)
    assert 'db_password' not in result
    with pytest.raises(ValueError,match='version_unavailable'):
        provide(cfg,'instance-1',required_fields={'source_version'})


def test_bound_publication_change_after_registration_fails_before_exec(tmp_path,monkeypatch):
    cfg,directory,root,count,job=_bundle(tmp_path,monkeypatch)
    record=load_local_command_rules(cfg)[0]
    monkeypatch.setattr(runtime,'load_local_command_rules',lambda _: [record])
    manifest=directory/'standalone-manifest.json'
    manifest.write_text(manifest.read_text()+' ')
    result=runtime.execute(job,config=cfg)
    assert result['reason']=='scenario_rules_bundle_integrity_mismatch'
    assert not count.exists()


def _online_bundle(tmp_path,monkeypatch):
    import shutil
    from mcd_agent import scenario_sync
    cfg,directory,root,count,job=_bundle(tmp_path,monkeypatch)
    cfg.mcc_token='fixture-token';cfg.mcc_url='https://mcc.invalid'
    manifest_path=directory/'standalone-manifest.json'
    manifest=json.loads(manifest_path.read_text())
    raw=(directory/'manifest.json').read_bytes()
    manifest['files'].append(dict(path='manifest.json',sha256=hashlib.sha256(raw).hexdigest(),size=len(raw)))
    manifest_path.write_text(json.dumps(manifest))
    content={p.name:p.read_bytes() for p in directory.iterdir() if p.is_file()}
    artifact=content['scenario.py']
    base='https://mcc.invalid/api/v1/agent/scenarios/debian/sample-scenario/1.0.0'
    row=dict(id='sample-scenario',version='1.0.0',entrypoint='scenario.py',package=dict(file='sample-scenario-1.0.0.sh',sha256='sha256:'+hashlib.sha256(artifact).hexdigest(),size=len(artifact)),dependencies=[],download_url=base+'/artifact',execution_contract='standalone-cli-v1',scenario_catalog=base+'/catalog/standalone-manifest.json',scenario_catalog_integrity=dict(sha256='sha256:'+hashlib.sha256(content['standalone-manifest.json']).hexdigest(),size=len(content['standalone-manifest.json'])))
    projection=scenario_sync._manifest_projection(family='debian',rows=[row])
    payload=dict(schema=scenario_sync.SYNC_SCHEMA,contract_version='1.0',family='debian',runtime_directory='scenario',replace=True,scenarios=[row],manifest_sha256='sha256:'+hashlib.sha256(scenario_sync._canonical(projection)).hexdigest())
    shutil.rmtree(Path(cfg.mcd_install_dir)/'runtime/scenario')
    calls=[]
    class Response:
        def __init__(self,data):self.data=data
        def __enter__(self):return self
        def __exit__(self,*a):pass
        def read(self,*a):return self.data
    def urlopen(request,**kwargs):
        calls.append(request.full_url)
        if request.full_url==base+'/artifact': return Response(artifact)
        prefix=base+'/catalog/'
        assert request.full_url.startswith(prefix)
        return Response(content[request.full_url[len(prefix):]])
    monkeypatch.setattr(scenario_sync.request,'urlopen',urlopen)
    return cfg,root,count,job,payload,content,calls


def test_online_pinned_closure_registers_executes_and_reuses_cache_without_requests(tmp_path,monkeypatch):
    from mcd_agent import scenario_sync
    cfg,root,count,job,payload,content,calls=_online_bundle(tmp_path,monkeypatch)
    assert scenario_sync.apply_sync(cfg,payload)['status']=='activated'
    assert len(calls)==4 # main bytes reused for closure entrypoint, not downloaded twice
    assert scenario_sync.read_runtime(cfg)['manifest_sha256']==payload['manifest_sha256']
    assert runtime.execute(job,config=cfg)['status']=='succeeded'
    calls.clear()
    assert scenario_sync.apply_sync(cfg,payload)['status']=='already_current'
    assert calls==[]
    # A corrupt required object alone is re-fetched; no catalog HEAD/GET.
    bundle=Path(cfg.mcd_install_dir)/'runtime/scenario/sample-scenario/1.0.0/bundle'
    (bundle/'scenario.py').write_bytes(b'corrupt')
    assert scenario_sync.apply_sync(cfg,payload)['status']=='activated'
    assert calls==[] # exact main bytes already exist in the artifact cache


def test_manually_seeded_exact_cache_activates_without_network_or_transport_provenance(tmp_path,monkeypatch):
    from mcd_agent import scenario_sync
    cfg,root,count,job,payload,content,calls=_online_bundle(tmp_path,monkeypatch)
    directory=Path(cfg.mcd_install_dir)/'runtime/scenario/sample-scenario/1.0.0'
    (directory/'bundle').mkdir(parents=True)
    for name,data in content.items():(directory/'bundle'/name).write_bytes(data)
    monkeypatch.setattr(scenario_sync.request,'urlopen',lambda *a,**k:pytest.fail('exact cache must not fetch or HEAD'))
    assert scenario_sync.apply_sync(cfg,payload)['status']=='activated'
    assert runtime.execute(job,config=cfg)['status']=='succeeded'


def test_bad_closure_pin_preserves_previous_active_catalog(tmp_path,monkeypatch):
    from mcd_agent import scenario_sync
    cfg,root,count,job,payload,content,calls=_online_bundle(tmp_path,monkeypatch)
    assert scenario_sync.apply_sync(cfg,payload)['status']=='activated'
    old=payload['manifest_sha256']
    payload['scenarios'][0]['scenario_catalog_integrity']['sha256']='sha256:'+'f'*64
    projection=scenario_sync._manifest_projection(family='debian',rows=payload['scenarios'])
    payload['manifest_sha256']='sha256:'+hashlib.sha256(scenario_sync._canonical(projection)).hexdigest()
    assert scenario_sync.apply_sync(cfg,payload)['status']=='failed'
    assert scenario_sync.read_runtime(cfg)['manifest_sha256']==old
    assert runtime.execute(job,config=cfg)['status']=='succeeded'


def test_receipt_schema_is_owned_by_rules_and_full_failure_is_preserved(tmp_path,monkeypatch):
    cfg,directory,root,count,job=_bundle(tmp_path,monkeypatch,schema='fixture-terminal-v1')
    job['input']['mode']='fail'
    result=runtime.execute(job,config=cfg)
    assert result['status']=='failed'
    assert result['terminal_receipt']['schema']=='fixture-terminal-v1'
    assert result['terminal_receipt']['scope']['label']==job['input']['label']
    assert runtime.execute(job,config=cfg)['no_replay']


@pytest.mark.parametrize('conditions,observed',[
    ([dict(**{'from':'selected_instance.source_version'},type='semver',minimum='6.0.0')],dict(source_version='5.4.0')),
    ([dict(**{'from':'selected_instance.install_type'},type='string',one_of=['zip'])],dict(install_type='composer')),
])
def test_published_applicability_blocks_before_materialization(tmp_path,monkeypatch,conditions,observed):
    cfg,directory,root,count,job=_bundle(tmp_path,monkeypatch)
    record=load_local_command_rules(cfg)[0]
    record['rules']['applicability']=dict(minimum_agent_version='1.7.96',conditions=conditions)
    monkeypatch.setattr(runtime,'load_local_command_rules',lambda _: [record])
    monkeypatch.setattr(runtime,'provide',lambda *a,**k:observed)
    monkeypatch.setattr(runtime,'_materialize',lambda _:pytest.fail('inapplicable script must not materialize'))
    assert runtime.execute(job,config=cfg)['reason']=='scenario_rules_not_applicable'
    assert not count.exists()


def test_cli_marker_binding_and_single_post_operation_refresh_survive_sync_failure(tmp_path,monkeypatch,capsys):
    from mcd_agent import cli,state_push
    from mcd_agent.patch_inventory import operation_may_change_patch_state
    cfg,directory,root,count,job=_bundle(tmp_path,monkeypatch,mutation_started=True)
    config_file=tmp_path/'mcd.toml';config_file.write_text('[runtime]\n')
    monkeypatch.setattr(cli,'load_config',lambda *a,**k:cfg)
    calls=[]
    def sync(*a,**kwargs):
        calls.append(kwargs)
        assert operation_may_change_patch_state(kwargs['reason'])
        return {'status':'ok'}
    monkeypatch.setattr(state_push,'sync_patch_inventory_after_operation',sync)
    def invoke():
        monkeypatch.setattr(sys,'argv',['mcd-cli','sample','invoke','--config',str(config_file),'--scenario-catalog-sha256',hashlib.sha256((directory/'standalone-manifest.json').read_bytes()).hexdigest(),*[s for k,v in job['input'].items() for s in ('--'+k.replace('_','-'),v)]])
        assert cli.main()==0
        output=capsys.readouterr().out
        assert output.count('MCD_SCENARIO_RECEIPT=')==1
        result=json.loads(output.removeprefix('MCD_SCENARIO_RECEIPT='))
        assert result['binding']['operation_id']==job['input']['operation_id']
        assert result['binding']['input_sha256']==hashlib.sha256(json.dumps(job['input'],ensure_ascii=True,sort_keys=True,separators=(',',':')).encode()).hexdigest()
        assert len(result['scenario']['rules_sha256'])==64
        return result
    assert invoke()['reconciliation']['status']=='ok'
    assert invoke()['no_replay']
    assert len(calls)==1 and count.read_text()=='1'
    job['input']['operation_id']='request-2'
    def unavailable(*a,**k):raise OSError('not for stdout')
    monkeypatch.setattr(state_push,'sync_patch_inventory_after_operation',unavailable)
    result=invoke()
    assert result['status']=='succeeded' and result['reconciliation']['status']=='pending'
    assert 'not for stdout' not in json.dumps(result)
    assert count.read_text()=='2'


def test_oversized_caller_value_fails_before_execution(tmp_path,monkeypatch):
    cfg,directory,root,count,job=_bundle(tmp_path,monkeypatch)
    job['input']['label']='x'*4097
    assert runtime.execute(job,config=cfg)['status']=='failed'
    assert not count.exists()


def test_unselected_optional_catalog_reference_does_not_block_generic_command(tmp_path,monkeypatch):
    cfg,directory,root,count,job=_bundle(tmp_path,monkeypatch)
    p=directory/'standalone-manifest.json';doc=json.loads(p.read_text())
    doc['patch_catalog']={'path':'unselected-optional.json'}
    p.write_text(json.dumps(doc))
    assert runtime.execute(job,config=cfg)['status']=='succeeded'
    assert count.read_text()=='1'


def test_unused_host_provider_is_not_resolved_for_existing_context(tmp_path,monkeypatch):
    from mcd_agent.scenario_context import provide
    from mcd_agent import inventory,mautic_version_cache,host_identity
    install=SimpleNamespace(instance_uid='fixture-1',root=str(tmp_path),name='sample',primary_domain='sample.invalid',install_type='zip')
    class Inventory:
        def __init__(self,*a,**kw):pass
        def list_instances(self):return [install]
        def close(self):pass
    monkeypatch.setattr(inventory,'InstanceInventory',Inventory)
    monkeypatch.setattr(mautic_version_cache,'read_cached_mautic_version',lambda _: '6.0.10')
    monkeypatch.setattr(mautic_version_cache,'read_mautic_version_evidence_read_only',lambda _: pytest.fail('must use cached version'))
    monkeypatch.setattr(host_identity,'resolve_agent_identity',lambda _:pytest.fail('unselected provider must not create a template marker'))
    assert provide(SimpleNamespace(state_db_path=str(tmp_path/'state.db')),'fixture-1', required_fields={'source_version'})['source_version']=='6.0.10'


def test_new_active_revision_supersedes_cached_history_without_duplicate_cli_tokens(tmp_path,monkeypatch):
    import shutil
    from mcd_agent import scenario_sync
    cfg,root,count,job,payload,content,calls=_online_bundle(tmp_path,monkeypatch)
    old=Path(cfg.mcd_install_dir)/'runtime/scenario/history/0.9.0'
    old.mkdir(parents=True)
    for name,data in content.items():(old/name).write_bytes(data)
    p=old/'manifest.json';doc=json.loads(p.read_text());doc['version']='0.9.0';p.write_text(json.dumps(doc))
    manifest=old/'standalone-manifest.json';doc=json.loads(manifest.read_text())
    for item in doc['files']:
        if item['path']=='manifest.json':item.update(sha256=hashlib.sha256(p.read_bytes()).hexdigest(),size=p.stat().st_size)
    manifest.write_text(json.dumps(doc))
    assert scenario_sync.apply_sync(cfg,payload)['status']=='activated'
    records=load_local_command_rules(cfg)
    assert len(records)==1 and records[0]['scenario_revision']=='1.0.0'
    from mcd_agent.cli import _build_parser
    _build_parser(records)
    assert old.exists() # immutable cached history stays on disk
    assert not any(url.endswith('/artifact') for url in calls)
    old_pin=hashlib.sha256((old/'standalone-manifest.json').read_bytes()).hexdigest()
    exact=load_local_command_rules(cfg,expected_catalog_sha256='sha256:'+old_pin)
    assert len(exact)==1 and exact[0]['scenario_revision']=='0.9.0'
    job['scenario_catalog_sha256']='sha256:'+old_pin
    result=runtime.execute(job,config=cfg)
    assert result['status']=='succeeded' and result['scenario']['catalog_sha256']==old_pin
    assert result['scenario']['revision']=='0.9.0'
    job['input']['operation_id']='must-not-run'
    job['scenario_catalog_sha256']='f'*64
    assert runtime.execute(job,config=cfg)['reason']=='scenario_command_pin_unavailable'
    assert count.read_text()=='1'


def test_ambiguous_manual_revisions_never_choose_a_local_latest(tmp_path,monkeypatch):
    import shutil
    cfg,directory,root,count,job=_bundle(tmp_path,monkeypatch)
    other=directory.parent/'2.0.0';shutil.copytree(directory,other)
    p=other/'manifest.json';doc=json.loads(p.read_text());doc['version']='2.0.0';p.write_text(json.dumps(doc))
    assert load_local_command_rules(cfg)==[]
    assert runtime.execute(job,config=cfg)['reason']=='scenario_command_not_registered'


def test_corrupt_active_publication_never_falls_back_to_cached_history(tmp_path,monkeypatch):
    from mcd_agent import scenario_sync
    cfg,root,count,job,payload,content,calls=_online_bundle(tmp_path,monkeypatch)
    old=Path(cfg.mcd_install_dir)/'runtime/scenario/history/0.9.0';old.mkdir(parents=True)
    for name,data in content.items():(old/name).write_bytes(data)
    p=old/'manifest.json';doc=json.loads(p.read_text());doc['version']='0.9.0';p.write_text(json.dumps(doc))
    p=old/'standalone-manifest.json';doc=json.loads(p.read_text())
    for item in doc['files']:
        if item['path']=='manifest.json':
            raw=(old/'manifest.json').read_bytes();item.update(size=len(raw),sha256=hashlib.sha256(raw).hexdigest())
    p.write_text(json.dumps(doc))
    assert scenario_sync.apply_sync(cfg,payload)['status']=='activated'
    active=Path(cfg.mcd_install_dir)/'runtime/scenario/sample-scenario/1.0.0/bundle/scenario.py'
    active.write_bytes(b'corrupt')
    assert load_local_command_rules(cfg)==[]
    assert not count.exists()


def test_unrelated_unavailable_object_does_not_hide_a_complete_selected_command(tmp_path,monkeypatch):
    from mcd_agent import scenario_sync
    cfg,root,count,job,payload,content,calls=_online_bundle(tmp_path,monkeypatch)
    assert scenario_sync.apply_sync(cfg,payload)['status']=='activated'
    p=Path(cfg.mcd_install_dir)/'runtime/scenario/manifest.json';doc=json.loads(p.read_text())
    other=deepcopy(doc['scenarios'][0]);other['id']='unavailable-other'
    other['scenario_catalog']=other['scenario_catalog'].replace('/sample-scenario/','/unavailable-other/')
    doc['scenarios'].append(other)
    projection=scenario_sync._manifest_projection(family='debian',rows=doc['scenarios'])
    doc['manifest_sha256']='sha256:'+hashlib.sha256(scenario_sync._canonical(projection)).hexdigest();p.write_text(json.dumps(doc))
    assert scenario_sync.read_runtime(cfg)=={}
    assert len(load_local_command_rules(cfg))==1
    assert runtime.execute(job,config=cfg)['status']=='succeeded'
    # Corrupt selection metadata itself never means "choose a local latest".
    p.write_text('broken selection')
    assert load_local_command_rules(cfg)==[]


def test_legacy_unpinned_url_does_not_hide_existing_preinstalled_command(tmp_path,monkeypatch):
    from mcd_agent import scenario_sync
    cfg,root,count,job,payload,content,calls=_online_bundle(tmp_path,monkeypatch)
    manual=Path(cfg.mcd_install_dir)/'runtime/scenario/preinstalled';manual.mkdir(parents=True)
    for name,data in content.items():(manual/name).write_bytes(data)
    del payload['scenarios'][0]['scenario_catalog_integrity']
    projection=scenario_sync._manifest_projection(family='debian',rows=payload['scenarios'])
    payload['manifest_sha256']='sha256:'+hashlib.sha256(scenario_sync._canonical(projection)).hexdigest()
    assert scenario_sync.apply_sync(cfg,payload)['status']=='activated'
    assert len(load_local_command_rules(cfg))==1
    assert runtime.execute(job,config=cfg)['status']=='succeeded'


@pytest.mark.parametrize('label_source', ['command.inputs.label', 'runtime.config_file'])
def test_pre_registration_rules_do_not_require_a_current_inventory_instance(tmp_path, monkeypatch, label_source):
    cfg, directory, root, count, job = _bundle(tmp_path, monkeypatch)
    cfg.config_file_path = str(tmp_path / 'mcd.toml')
    rules_path = directory / 'rules.json'
    rules = json.loads(rules_path.read_bytes())
    rules['context']['bindings']['application_root'] = 'command.inputs.expected_root'
    rules['context']['bindings']['label'] = label_source
    raw = json.dumps(rules).encode()
    rules_path.write_bytes(raw)
    reference = dict(file='rules.json', sha256=hashlib.sha256(raw).hexdigest(), size=len(raw))
    manifest_path = directory / 'manifest.json'
    manifest = json.loads(manifest_path.read_bytes())
    manifest['command_rules'] = reference
    manifest_path.write_text(json.dumps(manifest))
    standalone_path = directory / 'standalone-manifest.json'
    standalone = json.loads(standalone_path.read_bytes())
    for item in standalone['files']:
        if item['path'] == 'rules.json':
            item.update(sha256=reference['sha256'], size=reference['size'])
    standalone_path.write_text(json.dumps(standalone))
    monkeypatch.setattr(runtime, 'provide', lambda *a, **k: pytest.fail('unrequested instance provider'))
    result = runtime.execute(job, config=cfg)
    assert result['status'] == 'succeeded', result
    assert result['binding']['instance_uid'] == job['input']['instance_uid']
    expected_label = cfg.config_file_path if label_source == 'runtime.config_file' else job['input']['label']
    assert result['terminal_receipt']['scope']['label'] == expected_label
    assert count.read_text() == '1'
    assert runtime.execute(job, config=cfg)['no_replay']
    assert count.read_text() == '1'


def test_missing_required_instance_is_typed_and_never_materializes(tmp_path, monkeypatch):
    from mcd_agent import inventory
    from mcd_agent.scenario_context import provide
    cfg, directory, root, count, job = _bundle(tmp_path, monkeypatch)

    class Inventory:
        def __init__(self, *a, **kwargs): pass
        def list_instances(self): return []
        def close(self): pass

    monkeypatch.setattr(inventory, 'InstanceInventory', Inventory)
    monkeypatch.setattr(runtime, 'provide', provide)
    monkeypatch.setattr(runtime, '_materialize', lambda _: pytest.fail('missing binding must fail before staging'))
    result = runtime.execute(job, config=cfg)
    assert result['status'] == 'failed'
    assert result['reason'] == 'scenario_context_instance_not_current'
    assert not count.exists()
