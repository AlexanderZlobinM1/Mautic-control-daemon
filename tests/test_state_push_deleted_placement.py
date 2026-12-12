from types import SimpleNamespace
import time
import pytest
from mcd_agent.inventory import InstanceInventory
from mcd_agent import state_push


def test_control_result_refreshes_inventory_without_scenario_journal(tmp_path,monkeypatch):
    cfg=SimpleNamespace(state_db_path=str(tmp_path/'state.sqlite'),result_signing_key_path=str(tmp_path/'fixture-key'))
    selected=tmp_path/'selected';neighbor=tmp_path/'neighbor'
    with InstanceInventory(cfg.state_db_path) as inv:
        for name,root in [('selected.example.invalid',selected),('neighbor.example.invalid',neighbor)]:
            inv.add_or_update_manual(name=name,root=str(root),console_path=str(root/'bin/console'),local_php_path=None,
                mautic_major=7,db_host=None,db_port=None,db_name=None,db_user=None,db_password=None,db_table_prefix=None)
        old=inv.list_all_instances()
        old.sort(key=lambda item:item.root != str(selected))
    monkeypatch.setattr(state_push,'resolve_agent_identity',lambda cfg:{})
    monkeypatch.setattr(state_push,'state_identity_payload',lambda cfg:{'agent_id':'fixture','host_fingerprint':'fixture'})
    monkeypatch.setattr(state_push,'ControlStore',lambda *a:object())
    monkeypatch.setattr(state_push,'ensure_result_key',lambda path:(object(),{'key_id':'fixture'}))
    monkeypatch.setattr(state_push,'collect_signed_inventory',lambda **kw:{})
    pusher=state_push.MCCStatePusher.__new__(state_push.MCCStatePusher);pusher.cfg=cfg
    def completed_control(_store,**kwargs):
        with InstanceInventory(cfg.state_db_path) as inv:
            inv.conn.execute('DELETE FROM instances WHERE root=?',(str(selected),));inv.conn.commit()
        return [{'status':'succeeded'}]
    pusher._execute_pending_control_jobs=completed_control
    visited=[]
    class ReachedInventory(Exception):pass
    def observe(root):visited.append(root);raise ReachedInventory
    monkeypatch.setattr(state_push,'pending_migration_target',observe)
    with pytest.raises(ReachedInventory):
        pusher.build_payload(installs=old,profile_name='tiny',now_ts=time.time())
    assert visited==[str(neighbor)]
