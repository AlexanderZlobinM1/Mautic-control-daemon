import copy
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import sys
import tarfile
from types import SimpleNamespace

import pytest
from mcd_agent import service_profiles as profiles, service_profile_external as external
from mcd_agent import service_profile_observations as observations
from mcd_agent.commercial_portal import canonical_json


class Store:
    def __init__(self):
        self.values = {}
    def get_runtime_sync(self, key):
        return copy.deepcopy(self.values.get(key))
    def put_runtime_sync(self, key, value):
        self.values[key] = copy.deepcopy(value)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    cache = tmp_path / 'cache'
    cache.mkdir()
    marker = tmp_path / 'configured'
    observation = {'schema':observations.SCHEMA, 'status':'ok','component':'mysql',
                   'facts':{'engine':'fixture','engine_version':'1.2.3','cpu_count':8,'ram_mb':16384,'storage_kind':'unknown'},
                   'capabilities':['mysql-profile-next-start-v1']}
    script = '#!'+sys.executable+'\nimport sys,json\nfrom pathlib import Path\n'
    script += 'failed="--fail" in sys.argv\n'
    script += 'if "--dry-run" not in sys.argv and not failed: Path('+repr(str(marker))+').write_text("configured")\n'
    script += 'result={"status":"error" if failed else "planned" if "--dry-run" in sys.argv else "pending","runtime_observation":'+repr(observation)+'}\n'
    script += 'frame={"schema":"mcd-self-hosted-executable-output-v1","contract_version":"1.0","frame_type":"result","status":"failed" if failed else "succeeded","exit_code":7 if failed else 0,"completed":1,"total":1,"rollback":"not_attempted","result":result}\n'
    script += 'if failed: frame["error_code"]="fixture_policy_failed"\nprint(json.dumps(frame))\nsys.exit(7 if failed else 0)\n'
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer,mode='w:gz') as archive:
        data = script.encode()
        member=tarfile.TarInfo('recipe.py');member.size=len(data);member.mode=0o700
        archive.addfile(member,io.BytesIO(data))
    data=buffer.getvalue();digest=hashlib.sha256(data).hexdigest();key='observed-provider'
    row={'type':'script','key':key,'file':'bundles/provider.tar.gz','sha256':digest,'entrypoint':'recipe.py','run_mode':'direct','interactive':False}
    (cache/'manifest.json').write_text(json.dumps({'items':[row]}))
    archive_path=cache/'downloads'/key/f'{key}-{digest}.tar.gz';archive_path.parent.mkdir(parents=True);archive_path.write_bytes(data)
    cfg=SimpleNamespace(cluster_id=None,custom_cache_dir=str(cache),state_db_path=str(tmp_path/'state.sqlite'),mcc_url='https://controller.invalid',mcc_token='synthetic',custom_repo_base_url='',plugins_repo_base_url='',custom_manifest_path='manifest.json',custom_run_mode_default='direct')
    monkeypatch.setattr(observations,'_host',lambda cfg:'qa-host')
    monkeypatch.setattr(profiles,'resolve_agent_identity',lambda cfg:{'effective_hostname':'qa-host','effective_mcc_host_name':'qa-host'})
    from mcd_agent import custom_scripts
    monkeypatch.setattr(custom_scripts.urllib.request,'urlopen',lambda *a,**kw:pytest.fail('matching manual cache must stay offline'))
    profile={'apply_mode':'next_start','observation_only':True}
    fetched={'status':'ok','component':'mysql','resolved_plan_key':'qa','profile':profile}
    command=['custom','--no-detach','--expected-sha256',digest,key,'--','--composition','fixture','--selection','qa']
    fetched['external_handler']={'schema':'mcc-service-profile-external-handler-v1','transport':'mcd-custom-v1','component':'mysql','resolved_plan_key':'qa',
        'active':True,'state':'active','supported_apply_modes':['next_start'],'runtime_context':{'cluster_id':None},
        'minimum_runtime':{'required_capabilities':sorted(external.CUSTOM_RUNTIME_CAPABILITIES)},
        'profile_input':{'source':'response.profile','sha256':hashlib.sha256(canonical_json(profile)).hexdigest()},
        'artifact':{'media_type':'application/gzip','key':key,'sha256':digest,'entrypoint':'recipe.py'},
        'command':{'argv':command},'dry_run_command':{'argv':command+['--dry-run']}}
    calls=[]
    monkeypatch.setattr(profiles,'_post_json',lambda url,payload,*a,**kw:calls.append(copy.deepcopy(payload)) or copy.deepcopy(fetched))
    monkeypatch.setattr(profiles,'_cluster_db_maintenance_guard',lambda *a,**kw:None)
    return cfg,Store(),fetched,observation,marker,archive_path,calls


def change_profile(fetched, profile):
    fetched['profile']=profile
    fetched['external_handler']['profile_input']['sha256']=hashlib.sha256(canonical_json(profile)).hexdigest()


def test_actual_verified_offline_artifact_bootstraps_then_writes_with_same_protocol(setup):
    cfg,store,fetched,observation,marker,archive,calls=setup
    first=profiles.service_profiles_apply_once(cfg,component='mysql',dry_run=True,automatic_next_start=True,runtime_store=store)
    assert first['status']=='ok' and first['apply']['status']=='planned'
    assert first['runtime_observation_cached'] is True
    assert not marker.exists()
    assert 'mysql_runtime_facts' not in calls[0]
    context=observations.request_context(cfg,'mysql',store)
    assert context['mysql_runtime_facts']==observation['facts']
    assert context['service_profile_capabilities']==['mysql-profile-next-start-v1']
    assert context['service_profile_observation']['artifact']=={key:fetched['external_handler']['artifact'][key] for key in ('key','sha256','entrypoint')}
    assert not observations.automatic_write_ready(cfg,'mysql',fetched,store)  # probe remains read-only
    change_profile(fetched,{'apply_mode':'next_start','engine':'fixture','engine_version':'1.2.3'})
    second=profiles.service_profiles_apply_once(cfg,component='mysql',dry_run=True,automatic_next_start=True,runtime_store=store)
    assert second['status']=='ok' and second['apply']['status']=='pending'
    assert marker.read_text()=='configured'
    assert calls[-1]['mysql_runtime_facts']==observation['facts']


def test_explicit_dry_run_never_activates_automatic_write(setup):
    cfg,store,fetched,observation,marker,*_=setup
    profiles.service_profiles_apply_once(cfg,component='mysql',dry_run=True,runtime_store=store)
    change_profile(fetched,{'apply_mode':'next_start'})
    result=profiles.service_profiles_apply_once(cfg,component='mysql',dry_run=True,runtime_store=store)
    assert result['apply']['status']=='planned' and not marker.exists()


@pytest.mark.parametrize('corruption',['archive','manifest','host','facts','capabilities','receipt','artifact','mode'])
def test_changed_cache_or_binding_removes_support_without_fetch_or_repair(setup,monkeypatch,corruption):
    cfg,store,fetched,observation,marker,archive,calls=setup
    profiles.service_profiles_apply_once(cfg,component='mysql',dry_run=True,runtime_store=store)
    change_profile(fetched,{'apply_mode':'next_start'})
    assert observations.automatic_write_ready(cfg,'mysql',fetched,store)
    record=store.values['service_profile:mysql:runtime_observation']
    if corruption=='archive':archive.write_bytes(b'corrupt')
    elif corruption=='manifest':Path(cfg.custom_cache_dir,'manifest.json').unlink()
    elif corruption=='host':monkeypatch.setattr(observations,'_host',lambda cfg:'other-host')
    elif corruption=='facts':record['facts']={'nested':{'bad':1}}
    elif corruption=='capabilities':record['capabilities']=['bad capability']
    elif corruption=='receipt':record['receipt_sha256']='bad'
    elif corruption=='artifact':record['artifact']['sha256']='0'*64
    else:fetched['external_handler']['supported_apply_modes']=None
    assert not observations.automatic_write_ready(cfg,'mysql',fetched,store)
    if corruption!='mode':assert observations.request_context(cfg,'mysql',store)=={}
    assert not marker.exists()


def test_observation_from_valid_failed_terminal_is_independent_of_apply_outcome(setup):
    cfg,store,fetched,observation,marker,*_=setup
    fetched['external_handler']['command']['argv'].append('--fail')
    fetched['external_handler']['dry_run_command']['argv'].append('--fail')
    result=profiles.service_profiles_apply_once(cfg,component='mysql',dry_run=True,runtime_store=store)
    assert result['status']=='error' and result['runtime_observation_cached'] is True
    assert observations.request_context(cfg,'mysql',store)['mysql_runtime_facts']==observation['facts']
    assert not marker.exists()


def test_read_only_sqlite_lookup_never_creates_database_or_schema(setup):
    cfg,store,fetched,observation,marker,*_=setup
    assert observations.request_context(cfg,'mysql')=={}
    assert not Path(cfg.state_db_path).exists()
    profiles.service_profiles_apply_once(cfg,component='mysql',dry_run=True,runtime_store=store)
    with sqlite3.connect(cfg.state_db_path) as connection:
        connection.execute('CREATE TABLE runtime_sync(key TEXT,payload_json TEXT)')
        connection.execute('INSERT INTO runtime_sync VALUES(?,?)',('service_profile:mysql:runtime_observation',json.dumps(store.values['service_profile:mysql:runtime_observation'])))
    before=Path(cfg.state_db_path).read_bytes()
    assert observations.request_context(cfg,'mysql')['service_profile_capabilities']==observation['capabilities']
    assert Path(cfg.state_db_path).read_bytes()==before


def test_new_artifact_does_not_inherit_old_provider_automatic_permission(setup):
    cfg,store,fetched,observation,marker,*_=setup
    profiles.service_profiles_apply_once(cfg,component='mysql',dry_run=True,runtime_store=store)
    change_profile(fetched,{'apply_mode':'next_start'})
    fetched['external_handler']['artifact']['sha256']='b'*64
    assert not observations.automatic_write_ready(cfg,'mysql',fetched,store)
    assert not marker.exists()


def test_domain_semantic_capability_is_not_a_generic_runtime_claim(setup):
    cfg,store,fetched,observation,marker,*_=setup
    assert observations.CAPABILITY in external.CUSTOM_RUNTIME_CAPABILITIES
    assert 'mysql-profile-next-start-v1' not in external.CUSTOM_RUNTIME_CAPABILITIES
    fetched['external_handler']['minimum_runtime']['required_capabilities'].append('mysql-profile-next-start-v1')
    with pytest.raises(ValueError,match='capability_unavailable'):
        profiles.service_profiles_apply_once(cfg,component='mysql',dry_run=True,runtime_store=store)
    assert not store.values and not marker.exists()
