import io
import json
from pathlib import Path
import tarfile

import pytest
from mcd_agent import instance_migrate as m

UID='72ba7a6d-eea2-4c56-a7f8-103d6113f14e'


def archive_with_marker(profile_patch=None):
    out=io.BytesIO()
    profile={'schema':'mcd-instance-state-profile-v1','version':1,'profile':'active','instance_uid':UID,
             'instance_code':'00005','root':'/old/source/root','primary_domain':'fixture.example',
             'ownership_confirmed':True,'cluster_id':''}
    profile.update(profile_patch or {})
    entries={'payload.txt':b'actual transfer',
             '.mcd-instance-migration-target.json':b'{"schema":"source-marker","operation_id":"foreign"}',
             '.mcd-instance-identity.json':json.dumps({'schema':'mcd-instance-identity-v1','instance_uid':UID,
                'instance_code':'00005','root':'/old/source/root','primary_domain':'fixture.example',
                'updated_at_utc':'2026-12-11T00:00:00Z'}).encode(),
             '.mcd/state/instance-state.json':json.dumps(profile).encode()}
    with tarfile.open(fileobj=out,mode='w:gz') as t:
        for name,value in entries.items():
            info=tarfile.TarInfo(name);info.size=len(value);t.addfile(info,io.BytesIO(value))
    out.seek(0);return out


def args(tmp_path,monkeypatch):
    web=tmp_path/'www';web.mkdir();monkeypatch.setattr(m,'MIGRATION_ROOT',web)
    target=web/'fixture.example_00005'/'public_html'
    return target,dict(target_root=str(target),domains_json='["fixture.example"]',instance_uid=UID,
         instance_code='00005',operation_id='migration-run-0001',target_db_name='db_00005',target_db_user='db_00005')


def test_actual_tar_receiver_preserves_current_job_marker_not_source_marker(tmp_path,monkeypatch):
    target,kw=args(tmp_path,monkeypatch)
    result=m.receive_target_files(input_stream=archive_with_marker(),**kw)
    assert result['ok'] and result['operation_id']=='migration-run-0001'
    assert (target/'payload.txt').read_bytes()==b'actual transfer'
    marker=json.loads(m._migration_target_marker(target).read_text())
    assert marker['schema']=='mcd-instance-migration-target-v1'
    assert marker['target_root']==str(target) and marker['target_root_created'] is True
    assert marker['operation_id']=='migration-run-0001' and marker['instance_uid']==UID
    assert marker['target_db_name']=='db_00005' and marker['target_db_user']=='db_00005'
    assert not any(k in marker for k in ('database_created','database_user_created_hosts'))
    identity=json.loads((target/'.mcd-instance-identity.json').read_text())
    assert identity['root']==str(target) and identity['instance_uid']==UID
    copied_profile=json.loads((target/'.mcd/state/instance-state.json').read_text())
    assert copied_profile['profile']=='active' and copied_profile['root']==str(target)


@pytest.mark.parametrize('bad', [{'operation_id':'../unsafe-id'},{'target_db_name':'bad;drop'},{'target_db_user':''},{'instance_code':'NOPE!'}])
def test_invalid_job_binding_fails_before_target_creation(tmp_path,monkeypatch,bad):
    target,kw=args(tmp_path,monkeypatch);kw.update(bad)
    with pytest.raises((ValueError,RuntimeError)):
        m.receive_target_files(input_stream=archive_with_marker(),**kw)
    assert not target.exists()


def test_occupied_old_attempt_not_archived_or_overwritten(tmp_path,monkeypatch):
    target,kw=args(tmp_path,monkeypatch);target.mkdir(parents=True)
    marker=m._migration_target_marker(target);marker.write_text('{"old":"attempt"}')
    with pytest.raises(ValueError,match='ownership_mismatch'):
        m.receive_target_files(input_stream=archive_with_marker(),**kw)
    assert marker.read_text()=='{"old":"attempt"}'
    assert list(target.parent.iterdir())==[target]


def test_failed_tar_keeps_new_operation_claim(tmp_path,monkeypatch):
    target,kw=args(tmp_path,monkeypatch)
    with pytest.raises(RuntimeError,match='extraction failed'):
        m.receive_target_files(input_stream=io.BytesIO(b'not a tar archive'),**kw)
    marker=json.loads(m._migration_target_marker(target).read_text())
    assert marker['operation_id']==kw['operation_id'] and marker['target_root_created'] is True


def test_received_profile_remains_staged_until_verified_final_rescan(tmp_path,monkeypatch):
    from types import SimpleNamespace
    from mcd_agent import discovery
    from mcd_agent.inventory import InstanceInventory
    from mcd_agent.instance_identity import read_instance_state
    target,kw=args(tmp_path,monkeypatch)
    m.receive_target_files(input_stream=archive_with_marker(),**kw)
    (target/'bin').mkdir();(target/'bin/console').write_text('<?php')
    (target/'config').mkdir();(target/'config/local.php').write_text('<?php return [];')
    neighbor=tmp_path/'neighbor';(neighbor/'bin').mkdir(parents=True);(neighbor/'bin/console').write_text('<?php')
    (neighbor/'config').mkdir();(neighbor/'config/local.php').write_text('<?php return [];')
    monkeypatch.setattr(discovery,'_web_vhosts_from_server_configs',lambda:{str(target):['fixture.example'],str(neighbor):['neighbor.example']})
    monkeypatch.setattr(discovery,'_detect_mautic_major',lambda *a:7)
    monkeypatch.setattr(discovery,'discover_runtime_instances',lambda **k:[])
    cfg=SimpleNamespace(discovery_roots=[],exclude_path_contains=[],supported_mautic_majors=[7],custom_instances=[])
    with InstanceInventory(str(tmp_path/'state.db')) as inv:
        assert inv.rescan(cfg)==1
        marker=m._migration_target_marker(target);claim=json.loads(marker.read_text());claim['phase']='target_tls_verified';marker.write_text(json.dumps(claim))
        assert inv.rescan(cfg)==1 and marker.exists()
        assert inv.rescan(cfg,activate_verified_migrations=True)==2
        assert not marker.exists()
        assert {i.root for i in inv.list_instances()}=={str(target),str(neighbor)}
        profile=read_instance_state(target)
        assert profile['profile']=='active' and profile['ownership_confirmed'] is True
        assert profile['instance_uid']==UID and profile['instance_code']=='00005'


@pytest.mark.parametrize('bad',[{'instance_uid':'foreign-uid'},{'instance_code':'00006'},
    {'primary_domain':'neighbor.example'},{'root':'relative'},{'ownership_confirmed':'true'}])
def test_received_foreign_or_invalid_profile_never_activates(tmp_path,monkeypatch,bad):
    target,kw=args(tmp_path,monkeypatch)
    with pytest.raises(ValueError,match='migration_target_profile_'):
        m.receive_target_files(input_stream=archive_with_marker(bad),**kw)
    claim=json.loads(m._migration_target_marker(target).read_text())
    assert claim['operation_id']==kw['operation_id'] and claim['target_root_created'] is True
    assert claim.get('phase')!='target_tls_verified'


def test_received_artifact_meaning_is_preserved_instead_of_forced_active(tmp_path,monkeypatch):
    from mcd_agent.instance_identity import read_instance_state
    target,kw=args(tmp_path,monkeypatch)
    m.receive_target_files(input_stream=archive_with_marker({'profile':'artifact'}),**kw)
    assert read_instance_state(target)['profile']=='artifact'
    assert read_instance_state(target)['root']==str(target)
    assert m._migration_target_marker(target).exists()
