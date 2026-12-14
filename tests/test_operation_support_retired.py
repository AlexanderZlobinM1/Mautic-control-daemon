from test_operation_support import instance_fixture,record
from mcd_agent.operation_support import collect_operation_support
from mcd_agent.operation_support_context import selected_instance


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


def test_retired_operation_support_reads_exact_sibling_mcd_fallback_record(tmp_path):
    cfg, root = instance_fixture(tmp_path, 'selected')
    with __import__('sqlite3').connect(cfg.state_db_path) as connection:
        connection.execute('DELETE FROM instances')
    root.rmdir()
    metadata = root.parent / '.mcd'
    metadata.mkdir()
    (metadata / 'instance-state.json').write_text(__import__('json').dumps({
        'schema': 'mcd-instance-fallback-v1',
        'role': 'migration_artifact',
        'instance_uid': 'selected',
        'instance_code': '00007',
        'canonical_domain': 'selected.example.invalid',
        'install_type': 'composer',
        'local': {'root': str(root)},
        'active': {'root': str(tmp_path / 'active' / 'public_html')},
    }))

    selected = selected_instance(cfg, 'selected', expected_root=str(root),
                                 expected_domain='selected.example.invalid', include_retired=True)
    assert selected['instance_uid'] == 'selected'
    assert selected['application_root'] == str(root)
    assert selected['_retired_context'] is True
    assert selected['_root_present'] is False
