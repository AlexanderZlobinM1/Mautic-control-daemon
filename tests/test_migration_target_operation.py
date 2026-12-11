import io
import json
from pathlib import Path
import tarfile

import pytest
from mcd_agent import instance_migrate as m

UID='72ba7a6d-eea2-4c56-a7f8-103d6113f14e'


def archive_with_marker():
    out=io.BytesIO()
    with tarfile.open(fileobj=out,mode='w:gz') as t:
        for name,value in [('payload.txt',b'actual transfer'),('.mcd-instance-migration-target.json',b'{"schema":"source-marker","operation_id":"foreign"}'),('.mcd-instance-identity.json',json.dumps({'schema':'mcd-instance-identity-v1','instance_uid':UID,'instance_code':'00005','root':'/old/source/root','primary_domain':'fixture.example','updated_at_utc':'2026-12-11T00:00:00Z'}).encode()),('.mcd/state/instance-state.json',json.dumps({'schema':'mcd-instance-state-profile-v1','version':1,'profile':'active','instance_uid':UID,'instance_code':'00005','root':'/old/source/root','primary_domain':'fixture.example'}).encode())]:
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
    assert copied_profile['profile']=='active' and copied_profile['root']=='/old/source/root'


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
