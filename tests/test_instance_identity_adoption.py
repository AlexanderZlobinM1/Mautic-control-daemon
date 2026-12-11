import json
from pathlib import Path
from types import SimpleNamespace
import sys

import pytest
from mcd_agent.models import MauticInstall
from mcd_agent.inventory import InstanceInventory
from mcd_agent.instance_identity import (adopt_mcc_instance_identity, read_instance_identity,
    read_instance_state, write_instance_state, write_instance_identity)
from mcd_agent.maintenance_mode import instance_maintenance

UID='72ba7a6d-eea2-4c56-a7f8-103d6113f14e'


@pytest.fixture
def existing(tmp_path):
    cfg=SimpleNamespace(state_db_path=str(tmp_path/'state/mcd.db'),scheduler_pause_flag_path=str(tmp_path/'state/pause'))
    root=tmp_path/'selected'; neighbor=tmp_path/'neighbor';root.mkdir();neighbor.mkdir()
    selected=MauticInstall('legacy.example','legacy.example',str(root),str(root/'bin/console'),primary_domain='legacy.example')
    other=MauticInstall('neighbor-uid','neighbor.example',str(neighbor),str(neighbor/'bin/console'),primary_domain='neighbor.example')
    inv=InstanceInventory(cfg.state_db_path)
    inv._upsert_install(selected);inv._upsert_install(other)
    inv.conn.execute('CREATE TABLE IF NOT EXISTS runtime_sync(key TEXT PRIMARY KEY,payload_json TEXT NOT NULL,updated_at REAL NOT NULL)')
    inv.conn.execute("INSERT INTO runtime_sync VALUES('cycle', '{\"queued\":[1,2],\"running\":[3]}', 1)")
    inv.conn.commit();inv.close()
    kwargs=dict(root=str(root),domain='legacy.example',expected_legacy_uid='legacy.example',instance_uid=UID,instance_code='00005',operation_id='real-mcc-job-001')
    return cfg,selected,other,kwargs


def test_legacy_adoption_preserves_profile_gate_neighbor_and_queue(existing):
    cfg,selected,other,kw=existing
    write_instance_state(selected.root,profile='active',instance_uid=selected.instance_uid,primary_domain=selected.primary_domain,ownership_confirmed=True)
    instance_maintenance(cfg,selected,action='on')
    result=adopt_mcc_instance_identity(cfg,**kw)
    assert result['status']=='ok' and result['changed'] and result['operation_id']=='real-mcc-job-001'
    assert result['previous_instance_uid']=='legacy.example' and result['mutation_started'] is True
    assert read_instance_identity(selected.root)['instance_uid']==UID
    state=read_instance_state(selected.root)
    assert state['profile']=='active' and state['ownership_confirmed'] is True and state['instance_uid']==UID
    inv=InstanceInventory(cfg.state_db_path);rows=inv.list_all_instances()
    current=next(r for r in rows if r.root==selected.root)
    assert current.instance_uid==UID and current.instance_code=='00005'
    assert next(r for r in rows if r.root==other.root).instance_uid=='neighbor-uid'
    assert inv.conn.execute('SELECT payload_json FROM runtime_sync WHERE key=?',('cycle',)).fetchone()[0]=='{"queued":[1,2],"running":[3]}'
    inv.close()
    assert instance_maintenance(cfg,current)['active']
    assert not instance_maintenance(cfg,other)['active']
    # Artifact finalization must not make the preexisting fence inaccessible.
    write_instance_state(selected.root,profile='artifact',instance_uid=UID,instance_code='00005',primary_domain='legacy.example',ownership_confirmed=True)
    assert not instance_maintenance(cfg,current,action='off',expected_root=current.root,expected_domain=current.primary_domain)['active']
    replay=adopt_mcc_instance_identity(cfg,**kw)
    assert replay['status']=='ok' and not replay['changed'] and not replay['mutation_started']
    assert read_instance_state(selected.root)['profile']=='artifact'


@pytest.mark.parametrize('bad',[{'expected_legacy_uid':'wrong-legacy'},{'domain':'wrong.example'},{'instance_code':'NOPE!'},{'operation_id':'../invalid'}])
def test_bad_binding_rejected_before_marker_or_inventory_change(existing,bad):
    cfg,selected,other,kw=existing;kw.update(bad)
    result=adopt_mcc_instance_identity(cfg,**kw)
    assert result['status']=='error' and result['mutation_started'] is False
    assert read_instance_identity(selected.root) is None
    inv=InstanceInventory(cfg.state_db_path);assert next(r for r in inv.list_all_instances() if r.root==selected.root).instance_uid=='legacy.example';inv.close()


def test_other_authoritative_marker_is_not_overwritten(existing):
    cfg,selected,other,kw=existing
    write_instance_identity(selected.root,instance_uid='existing-registry-id',instance_code='00006',primary_domain='legacy.example')
    before=(Path(selected.root)/'.mcd-instance-identity.json').read_bytes()
    result=adopt_mcc_instance_identity(cfg,**kw)
    assert result['reason']=='instance_identity_adoption_identity_conflict'
    assert (Path(selected.root)/'.mcd-instance-identity.json').read_bytes()==before


def test_uid_collision_is_not_renamed_with_local_suffix(existing):
    cfg,selected,other,kw=existing
    inv=InstanceInventory(cfg.state_db_path);inv.conn.execute('UPDATE instances SET instance_uid=? WHERE root=?',(UID,other.root));inv.conn.commit();inv.close()
    result=adopt_mcc_instance_identity(cfg,**kw)
    assert result['reason']=='instance_identity_adoption_uid_conflict' and result['mutation_started'] is False
    assert read_instance_identity(selected.root) is None


def test_marker_write_failure_rolls_back_without_queue_reset(existing,monkeypatch):
    from mcd_agent import instance_identity as identity
    cfg,selected,other,kw=existing
    def fail(*a,**k):raise OSError('fixture write failure')
    monkeypatch.setattr(identity,'write_instance_identity',fail)
    result=adopt_mcc_instance_identity(cfg,**kw)
    assert result['status']=='error' and result['mutation_started'] is False
    inv=InstanceInventory(cfg.state_db_path)
    assert next(r for r in inv.list_all_instances() if r.root==selected.root).instance_uid=='legacy.example'
    assert inv.conn.execute('SELECT COUNT(*) FROM runtime_sync').fetchone()[0]==1;inv.close()


def test_normal_cli_adopts_and_returns_machine_receipt(existing,monkeypatch,capsys):
    from mcd_agent import cli
    cfg,selected,other,kw=existing
    monkeypatch.setattr(cli,'load_config',lambda *a,**k:cfg)
    monkeypatch.setattr(cli,'maybe_notify_update',lambda *a:None)
    monkeypatch.setattr(cli,'_push_state_after_change',lambda *a,**k:None)
    monkeypatch.setattr(sys,'argv',['mcd-cli','instances','bind-identity','--root',selected.root,'--expected-domain','legacy.example','--expected-legacy-uid','legacy.example','--instance-uid',UID,'--instance-code','00005','--operation-id','real-mcc-job-001','--json'])
    assert cli.main()==0
    result=json.loads(capsys.readouterr().out)
    assert result['schema']=='mcd-instance-identity-adoption-v1' and result['status']=='ok'
    assert read_instance_identity(selected.root)['instance_uid']==UID


def test_focused_cli_can_release_existing_fence_after_artifact_finalization(existing,monkeypatch,capsys):
    from mcd_agent import cli
    cfg,selected,other,kw=existing
    assert adopt_mcc_instance_identity(cfg,**kw)['status']=='ok'
    inv=InstanceInventory(cfg.state_db_path)
    selected=next(i for i in inv.list_all_instances() if i.root==selected.root)
    inv.close()
    instance_maintenance(cfg,selected,action='on')
    write_instance_state(selected.root,profile='artifact',instance_uid=UID,instance_code='00005',primary_domain=selected.primary_domain,ownership_confirmed=True)
    monkeypatch.setattr(cli,'load_config',lambda *a,**k:cfg)
    monkeypatch.setattr(cli,'focused_running_observation',lambda *a:{'running_observation_complete':True,'drained':True,'running_tasks':{'tracked':0,'external':0,'sql':0}})
    monkeypatch.setattr(sys,'argv',['mcd-cli','maintenance','off','--instance-uid',UID,'--expected-root',selected.root,'--expected-domain',selected.primary_domain,'--json'])
    assert cli.main()==0
    result=json.loads(capsys.readouterr().out)
    assert result['status']=='ok' and result['admission']=='open' and not result['active']
    assert read_instance_state(selected.root)['profile']=='artifact'
    assert not instance_maintenance(cfg,other)['active']
