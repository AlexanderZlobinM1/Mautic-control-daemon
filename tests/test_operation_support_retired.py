from types import SimpleNamespace
from mcd_agent.inventory import InstanceInventory
from mcd_agent.operation_support import collect_operation_support
from mcd_agent.operation_support_providers import _native_system_operations


def test_actual_native_delete_supports_cached_missing_legacy_root_without_code(tmp_path):
    root=tmp_path/'missing';domain='selected.example.invalid';uid='adea3633-a71f-4a5b-98f5-719484835574'
    cfg=SimpleNamespace(state_db_path=str(tmp_path/'state.db'))
    with InstanceInventory(cfg.state_db_path) as inv:
        inv.add_or_update_manual(name=domain,root=str(root),console_path=str(root/'bin/console'),local_php_path=None,
            mautic_major=7,db_host=None,db_port=None,db_name=None,db_user=None,db_password=None,db_table_prefix=None)
        inv.conn.execute('UPDATE instances SET instance_uid=?,primary_domain=?,source=?,runtime=?,install_type=?',
                         (domain,domain,'artifact','host','composer'));inv.conn.commit()
    result=collect_operation_support(cfg,instance_uid=uid,expected_root=str(root),expected_domain=domain,
                                    native=_native_system_operations())
    assert result['status']=='ok',result
    assert [item['operation_id'] for item in result['operations']]==['mautic-delete:delete']
    row=result['operations'][0]
    assert row['command']['inputs']['required']==[]
    assert '--domain' in row['command']['fixed_arguments'] and domain in row['command']['fixed_arguments']
    assert '--instance-code' not in row['command']['fixed_arguments']
