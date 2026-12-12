from test_operation_support import instance_fixture,record
from mcd_agent.operation_support import collect_operation_support


def test_missing_cached_placement_only_advertises_declared_retired_handler(tmp_path):
    cfg,root=instance_fixture(tmp_path,'selected')
    root.rmdir()
    row=record(tmp_path)
    row['rules']['context']={'inventory':{'include_retired':True}}
    foreign=record(tmp_path)
    foreign['rules']['module']={'id':'unrelated','capability':'apply'}
    foreign['rules']['command']['tokens']=['unrelated','apply']
    before=__import__('pathlib').Path(cfg.state_db_path).read_bytes()
    result=collect_operation_support(cfg,instance_uid='selected',expected_root=str(root),
        expected_domain='selected.example.invalid',native=[],scenarios=[row,foreign])
    assert result['status']=='ok'
    assert [item['operation_id'] for item in result['operations']]==['fixture:fresh_install']
    assert __import__('pathlib').Path(cfg.state_db_path).read_bytes()==before
    assert collect_operation_support(cfg,instance_uid='selected',native=[],scenarios=[row])['status']=='failed'
    bad=collect_operation_support(cfg,instance_uid='selected',expected_root=str(root),expected_domain='foreign.example.invalid',native=[],scenarios=[row])
    assert bad['status']=='failed' and bad['operations']==[]
