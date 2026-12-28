from types import SimpleNamespace
from unittest.mock import patch

import pytest
from mcd_agent import contact_field_metadata_report as metadata
from mcd_agent import state_push
from mcd_agent.models import DBConfig


class Store:
    def __init__(self): self.values = {}
    def get_runtime_sync(self, key): return self.values.get(key)
    def put_runtime_sync(self, key, value): self.values[key] = value


def instance(uid='one', root='/one'):
    return SimpleNamespace(instance_uid=uid, root=root, db=DBConfig('localhost',3306,'fixture','fixture','','ss_'))


def report(fields):
    return {**metadata.contact_field_metadata_error('fixture'), 'status':'ok', 'fields':fields,'field_count':len(fields),'errors':[]}


def test_new_field_appears_on_next_ordinary_interval_and_restart_reuses_durable_state():
    store, inst = Store(), instance()
    first = report([{'alias':'email'}])
    second = report([{'alias':'email'},{'alias':'new_custom'}])
    with patch.object(metadata,'collect_contact_field_metadata_report',side_effect=[first,second]) as collect:
        a=metadata.observe(inst,store,now_ts=100,interval_sec=60)
        assert metadata.observe(inst,store,now_ts=159,interval_sec=60)==a
        b=metadata.observe(instance(),store,now_ts=160,interval_sec=60)
    assert collect.call_count==2 and b['fields'][-1]['alias']=='new_custom'
    assert b['complete'] and not b['last_known']


def test_error_preserves_last_known_and_ordinary_retry_restores_complete():
    store, inst=Store(),instance()
    with patch.object(metadata,'collect_contact_field_metadata_report',side_effect=[report([{'alias':'email'}]),RuntimeError('secret DB detail'),report([])]):
        a=metadata.observe(inst,store,now_ts=100,interval_sec=60)
        b=metadata.observe(inst,store,now_ts=160,interval_sec=60)
        assert b['fields']==a['fields'] and b['last_known'] and not b['complete']
        assert b['last_known_generated_at']==a['generated_at']
        assert 'secret' not in str(b)
        c=metadata.observe(inst,store,now_ts=220,interval_sec=60)
    assert c['status']=='ok' and c['complete'] and c['fields']==[] and not c['last_known']


def test_first_failure_is_not_authoritative_empty_and_other_instance_continues():
    store=Store()
    with patch.object(metadata,'collect_contact_field_metadata_report',side_effect=[RuntimeError('private'),report([{'alias':'email'}])]):
        a=metadata.observe(instance(),store,now_ts=100,interval_sec=60)
        b=metadata.observe(instance('two','/two'),store,now_ts=100,interval_sec=60)
    assert a['status']=='error' and not a['complete'] and not a['last_known'] and a['fields']==[]
    assert b['complete'] and b['fields']


def test_cache_binding_change_and_clock_rollback_refresh():
    store=Store()
    with patch.object(metadata,'collect_contact_field_metadata_report',return_value=report([])) as collect:
        metadata.observe(instance(),store,now_ts=100,interval_sec=60)
        metadata.observe(instance(root='/changed'),store,now_ts=101,interval_sec=60)
        metadata.observe(instance(root='/changed'),store,now_ts=99,interval_sec=60)
    assert collect.call_count==3


def test_timestamps_do_not_create_semantic_state_change():
    a={'instances':[{'instance_uid':'one','contact_field_metadata':{'fields':[],'generated_at':'a','last_known_generated_at':'b','complete':True}}]}
    b={'instances':[{'instance_uid':'one','contact_field_metadata':{'fields':[],'generated_at':'c','last_known_generated_at':None,'complete':True}}]}
    assert state_push.stable_change_payload(a)==state_push.stable_change_payload(b)


def pusher_fixture(tmp_path, monkeypatch, store):
    """Keep the ordinary publisher real; isolate unrelated host probes."""
    from dataclasses import replace
    from mcd_agent.config import load_config
    path=tmp_path/'mcd.toml'
    path.write_text('')
    cfg=replace(load_config(str(path),allow_recover_from_mcc=False),state_db_path=str(tmp_path/'state.db'),mcc_push_enabled=True,mcc_url='http://127.0.0.1',mcc_token='fixture',mcc_push_interval_sec=60)
    for name in ('collect_inventory','collect_signed_inventory','external_component_capability_projection','_plugin_inventory_observation','_detect_sender_profile','collect_message_queue_snapshot','read_logical_issues_snapshot','backup_state_for_push','backup_profile_for_push','backup_profile_sync_payload','collect_maintenance_state','collect_mautic_install_readiness','read_scenario_runtime','_runtime_overrides_for_state_push','_read_pending_instance_change_events','_observe_mautic_version_change','mark_state_snapshot_push_result_mysql','resolve_agent_identity','drain_upgrade_evidence_outbox'):
        if hasattr(state_push,name): monkeypatch.setattr(state_push,name,lambda *a,**kw:{})
    monkeypatch.setattr(state_push,'state_identity_payload',lambda cfg:{'agent_id':'fixture','host_fingerprint':'fixture'})
    monkeypatch.setattr(state_push,'collect_mautic_version',lambda *a,**kw:'7.2.3')
    for name in ('_apt_state','_cluster_db_state','_state_backend_payload','_cluster_assets_payload','_store_state_snapshot'):
        monkeypatch.setattr(state_push.MCCStatePusher,name,lambda *a,**kw:{})
    monkeypatch.setattr(state_push.InstanceSizeCache,'collect',lambda *a,**kw:{})
    return state_push.MCCStatePusher(cfg,runtime_store=store)


def test_ordinary_state_push_sends_new_field_and_durable_restart_no_ui(tmp_path, monkeypatch):
    import json
    from io import BytesIO
    from mcd_agent import api
    from mcd_agent.daemon import TaskStore
    from mcd_agent.models import MauticInstall
    store=TaskStore(str(tmp_path/'state.db'))
    pusher=pusher_fixture(tmp_path,monkeypatch,store)
    inst=MauticInstall('one','one','/fixture','/fixture/bin/console',db=instance().db)
    received=[]
    def receive(req,**kw):
        assert req.get_method()=='POST' and req.full_url.endswith('/api/v1/agent/state')
        received.append(json.loads(req.data)['instances'][0]['contact_field_metadata'])
        response = BytesIO(b'{}')
        response.status = 200
        return response
    monkeypatch.setattr(api, 'registration_for_state', lambda *args, **kwargs: {
        'mcc_origin': 'https://mcc.example', 'state_credential': 'fixture-state-bearer',
        'host_uid': 'host', 'agent_id': 'agent', 'generation': 1, 'sequence': 1,
    })
    monkeypatch.setattr(api, 'http_request', SimpleNamespace(
        build_opener=lambda *handlers: SimpleNamespace(open=receive),
    ))
    with patch.object(metadata,'collect_contact_field_metadata_report',side_effect=[report([{'alias':'email'}]),report([{'alias':'email'},{'alias':'new_custom'}])]) as collect:
        for now in [100,160]:
            payload=pusher.build_payload(installs=[inst],profile_name='fixture',now_ts=now,include_signals=False)
            assert pusher.send(payload)[0]
        store.close()
        store=TaskStore(str(tmp_path/'state.db'))
        pusher=pusher_fixture(tmp_path,monkeypatch,store)
        payload=pusher.build_payload(installs=[inst],profile_name='fixture',now_ts=161,include_signals=False)
        assert pusher.send(payload)[0]
        assert collect.call_count==2
    store.close()
    assert received[0]['field_count']==1 and received[1]['field_count']==2
    assert received[1]['fields'][-1]['alias']=='new_custom'
    assert received[2]==received[1]


def test_registered_state_sends_capabilities_and_metadata_on_first_and_event_push(tmp_path, monkeypatch):
    from contextlib import closing
    import json
    from io import BytesIO

    from mcd_agent import __version__, api, api_mautic_queue
    from mcd_agent.daemon import TaskStore
    from mcd_agent.enrollment import EnrollmentResult
    from mcd_agent.models import MauticInstall

    with closing(TaskStore(str(tmp_path / "state.db"))) as store:
        cfg = pusher_fixture(tmp_path, monkeypatch, store).cfg
        root = str(tmp_path / "public_html")
        domain = "instance.example"
        install = MauticInstall("instance-uid", "instance", root, f"{root}/bin/console",
                                primary_domain=domain, domains=[domain], db=instance().db)
        with_state = api.APICredentialStore(tmp_path / "mcd-api-auth.db")
        try:
            with_state.install_registration(EnrollmentResult(
                "registration-id", "registered-host", "registered-agent", 7,
                "https://team-00001.mcd-mcc.link/api/v1/agent", "enrolled",
                "https://mcc.example", "fixture-state-bearer",
            ), "fixture-inbound-bearer")
        finally:
            with_state.close()

        support = {"schema": "mcd-operation-support-v1", "status": "ok", "operations": []}
        queue = {"status": "ok", "pending": 2}
        observed_bindings = []

        def observe_support(cfg, *, instance_uid, expected_root, expected_domain, scenarios):
            observed_bindings.append((instance_uid, expected_root, expected_domain))
            return dict(support)

        monkeypatch.setattr("mcd_agent.mcc_instance_operations.collect_operation_support", observe_support)
        monkeypatch.setattr(state_push, "collect_message_queue_snapshot", lambda item: queue)
        monkeypatch.setattr(state_push, "ensure_seeded", lambda *args: None)
        monkeypatch.setattr(state_push, "InstanceInventory", lambda *args: SimpleNamespace(
            list_all_instances=lambda: [install], close=lambda: None,
        ))
        monkeypatch.setattr("mcd_agent.instance_inventory_reconcile.reconcile_recorded_deletions", lambda *a: {})
        monkeypatch.setattr("mcd_agent.mautic_patch_public_catalog.fetch_catalog", lambda *a: {})
        monkeypatch.setattr("mcd_agent.signals.collect_signals", lambda **kw: {})
        monkeypatch.setattr("mcd_agent.web_availability.collect_web_availability", lambda *a: None)
        sent = []

        def receive(req, *, timeout):
            assert req.get_method() == "POST"
            assert req.full_url == "https://mcc.example/api/v1/agent/state"
            assert req.get_header("Authorization") == "Bearer fixture-state-bearer"
            sent.append((req.get_header("User-agent"), json.loads(req.data)))
            response = BytesIO(b"{}")
            response.status = 200
            return response

        monkeypatch.setattr(api, "http_request", SimpleNamespace(
            build_opener=lambda *handlers: SimpleNamespace(open=receive),
        ))
        with patch.object(metadata, "collect_contact_field_metadata_report", return_value=report([{"alias": "email"}])):
            assert state_push.push_state_now(cfg, runtime_store=store, include_signals=True) == (
                True, "http_200",
            )
            assert state_push.push_state_now(cfg, runtime_store=store, include_signals=False) == (True, "http_200")

    for sequence, (agent, payload) in enumerate(sent, start=1):
        assert agent == f"mcd-agent/{__version__} corporate-managed/1.0"
        assert (payload["host_uid"], payload["agent_id"], payload["generation"], payload["sequence"]) == (
            "registered-host", "registered-agent", 7, sequence,
        )
        assert payload["api_capabilities"] == {**api_mautic_queue.capability(cfg), "plugin_operations": ["plugin-status"]}
        assert "import" in payload["api_capabilities"]["run_all_tasks"]
        assert "permissions-repair" in payload["api_capabilities"]["mautic_tasks"]
        row, = payload["instances"]
        assert (row["instance_uid"], row["root"], row["domains"]) == ("instance-uid", root, [domain])
        assert row["operation_support"] == support
        assert row["contact_field_metadata"]["fields"] == [{"alias": "email"}]
        assert row["message_queue"] == queue
    assert len(sent) == 2
    assert observed_bindings == [("instance-uid", root, domain)] * 2


def test_report_hard_query_bound_overflow_is_not_authoritative_empty():
    from test_contact_field_metadata_report import FakeDB
    db=FakeDB([{'field_alias':'x'}]*(metadata.MAX_FIELDS+1))
    with pytest.raises(ValueError,match='limit_exceeded'):
        metadata.collect_contact_field_metadata_report(db)
    assert 'LIMIT 5001' in db.query
    assert "'lead'" in db.query and 'WHERE' in db.query
