import json
from types import SimpleNamespace
import pytest
from mcd_agent.inventory import InstanceInventory
from mcd_agent.scenario_context import provide
from mcd_agent.scenario_rules import ScenarioRulesError

UID='adea3633-a71f-4a5b-98f5-719484835574';DOMAIN='source.example.invalid'


@pytest.fixture
def context(tmp_path):
    cfg=SimpleNamespace(state_db_path=str(tmp_path/'state.sqlite'))
    root=tmp_path/'already-removed'
    with InstanceInventory(cfg.state_db_path) as inventory:
        inventory.add_or_update_manual(name=DOMAIN,root=str(root),console_path=str(root/'bin/console'),local_php_path=None,
            mautic_major=7,db_host=None,db_port=None,db_name=None,db_user=None,db_password=None,db_table_prefix=None,
            instance_uid=DOMAIN)
        inventory.conn.execute('UPDATE instances SET source=?,primary_domain=?,db_host=?,db_port=?,db_name=?,db_user=? WHERE root=?',
            ('artifact',DOMAIN,'localhost',3306,'baza_source','korisnik_source',str(root)));inventory.conn.commit()
    return cfg,root


def test_missing_folder_uses_actual_cached_db_without_password_or_target_name_guess(context):
    cfg,root=context
    result=provide(cfg,UID,required_fields={'application_root','primary_domain','database_name','database_user','database_consumers_json'},
        include_retired=True,expected_root=str(root),expected_domain=DOMAIN)
    assert result['instance_uid']==UID and result['application_root']==str(root)
    assert result['database_name']=='baza_source' and result['database_user']=='korisnik_source'
    assert result['instance_code'] is None
    assert 'password' not in json.dumps(result)
    consumers=json.loads(result['database_consumers_json'])
    assert consumers['complete'] is True and consumers['scope']=='registered_instance_inventory'
    assert consumers['consumers'][0]['database_name']=='baza_source'


def test_missing_inventory_row_uses_exact_sibling_mcd_artifact_record(tmp_path):
    cfg = SimpleNamespace(state_db_path=str(tmp_path/'state.sqlite'))
    root = tmp_path/'artifact'/'public_html'
    root.parent.mkdir()
    with InstanceInventory(cfg.state_db_path):
        pass
    metadata = root.parent/'.mcd'
    metadata.mkdir()
    metadata.joinpath('instance-state.json').write_text(json.dumps({
        'schema': 'mcd-instance-fallback-v1', 'role': 'migration_artifact',
        'instance_uid': UID, 'instance_code': '00007',
        'canonical_domain': DOMAIN, 'install_type': 'composer',
        'local': {'root': str(root)}, 'active': {'root': '/var/www/other/public_html'},
    }))
    result = provide(cfg, UID, required_fields={'application_root', 'primary_domain', 'domains_json', 'instance_code'},
                     include_retired=True, expected_root=str(root), expected_domain=DOMAIN)
    assert result['application_root'] == str(root)
    assert result['primary_domain'] == DOMAIN
    assert result['instance_code'] == '00007'


@pytest.mark.parametrize('bad',['root','domain','uid'])
def test_context_never_rebinds_foreign_root_domain_or_uuid(context,bad):
    cfg,root=context;expected_root=str(root);expected_domain=DOMAIN
    if bad=='root':expected_root=str(root.parent/'other')
    if bad=='domain':expected_domain='other.example.invalid'
    if bad=='uid':
        with InstanceInventory(cfg.state_db_path) as inventory:
            inventory.conn.execute('UPDATE instances SET instance_uid=?',('92a6e787-b59d-43bb-899c-e3e9fc7f8594',));inventory.conn.commit()
    with pytest.raises(ScenarioRulesError):provide(cfg,UID,required_fields={'application_root'},include_retired=True,expected_root=expected_root,expected_domain=expected_domain)


def test_unknown_cached_db_is_none_not_invented_from_code(context):
    cfg,root=context
    with InstanceInventory(cfg.state_db_path) as inventory:
        inventory.conn.execute('UPDATE instances SET db_name=NULL,db_user=NULL');inventory.conn.commit()
    result=provide(cfg,UID,required_fields={'database_name','database_user','database_consumers_json'},
        include_retired=True,expected_root=str(root),expected_domain=DOMAIN)
    assert result['database_name'] is None and result['database_user'] is None
    assert json.loads(result['database_consumers_json'])['complete'] is False


def test_runtime_php_symlink_is_normalized_to_verified_executable(context):
    cfg, root = context
    target = root.parent / 'php8.4'
    target.write_text('#!/bin/sh\n', encoding='utf-8')
    target.chmod(0o755)
    link = root.parent / 'php'
    link.symlink_to(target)
    with InstanceInventory(cfg.state_db_path) as inventory:
        inventory.conn.execute('UPDATE instances SET runtime_php_bin=? WHERE root=?', (str(link), str(root)))
        inventory.conn.commit()

    result = provide(cfg, UID, required_fields={'php_bin'}, include_retired=True,
                     expected_root=str(root), expected_domain=DOMAIN)
    assert result['php_bin'] == str(target)


def test_missing_absolute_runtime_php_fails_closed(context):
    cfg, root = context
    missing = root.parent / 'missing-php'
    with InstanceInventory(cfg.state_db_path) as inventory:
        inventory.conn.execute('UPDATE instances SET runtime_php_bin=? WHERE root=?', (str(missing), str(root)))
        inventory.conn.commit()

    with pytest.raises(ScenarioRulesError, match='runtime_executable'):
        provide(cfg, UID, required_fields={'php_bin'}, include_retired=True,
                expected_root=str(root), expected_domain=DOMAIN)
