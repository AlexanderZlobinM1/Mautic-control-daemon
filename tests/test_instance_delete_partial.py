import itertools
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from mcd_agent import instance_delete as delete
from mcd_agent import instance_delete_database as database
from mcd_agent.inventory import InstanceInventory


class SQLFixture:
    def __init__(self, *, db=True, user=True, grants=None):
        self.db = db
        self.hosts = {'localhost'} if user else set()
        self.grants = grants
        self.calls = []

    def __call__(self, statement, **endpoint):
        self.calls.append((statement,endpoint))
        assert endpoint.get('host') == '127.0.0.1' or endpoint.get('host') == 'localhost'
        assert str(endpoint.get('port')) == '3306'
        if statement.startswith('SELECT User, Host'):
            return '\n'.join('chosen\t'+host for host in sorted(self.hosts))
        if statement == "SHOW VARIABLES LIKE 'mandatory_roles'":
            return ''
        if statement == 'SELECT @@version':
            return '8.4.13'
        if statement == 'SELECT @@GLOBAL.partial_revokes':
            return '1'
        if statement == 'SHOW GRANTS':
            return 'GRANT ALL PRIVILEGES ON *.* TO admin'
        if statement.startswith('SHOW GRANTS'):
            return self.grants if self.grants is not None else 'GRANT USAGE ON *.* TO `chosen`@`localhost`\nGRANT ALL PRIVILEGES ON `selected_db`.* TO `chosen`@`localhost`'
        if statement.startswith('SELECT DISTINCT COALESCE'):
            return ''
        if statement.startswith('SELECT SCHEMA_NAME'):
            return 'selected_db' if self.db else ''
        if statement.startswith('DROP DATABASE'):
            self.db = False
            return ''
        if statement.startswith('DROP USER'):
            self.hosts.discard(statement.rsplit('@',1)[1].strip("'"))
            return ''
        raise AssertionError(statement)


def make_plan(root):
    return delete.InstanceDeletePlan(root,None,['selected.example.invalid'],[],
        'selected_db','127.0.0.1','3306','chosen','',True,True,True,artifact_scope=True)


@pytest.mark.parametrize('bits', list(itertools.product((False,True),repeat=5)))
def test_any_resource_presence_combination(tmp_path, monkeypatch, bits):
    folder, db, user, vhost, cert = bits
    root=tmp_path/'selected'/'public_html'
    if folder:
        root.mkdir(parents=True)
        (root/'owned.txt').write_text('selected')
    neighbor=tmp_path/'neighbor.txt';neighbor.write_bytes(b'unchanged')
    sql=SQLFixture(db=db,user=user)
    plan=make_plan(root)
    cfg=SimpleNamespace(state_db_path=str(tmp_path/'state.sqlite'))
    with InstanceInventory(cfg.state_db_path):
        pass
    def nginx(plan,result):
        if vhost: result['deleted']['vhost'].append('/fixture/owned.conf')
        return set()
    monkeypatch.setattr(delete,'build_delete_plan',lambda **_:plan)
    monkeypatch.setattr(delete.os,'geteuid',lambda:0)
    monkeypatch.setattr(delete,'_mysql_exec',sql)
    monkeypatch.setattr(delete,'_remove_nginx_configs_safely',nginx)
    monkeypatch.setattr(delete,'_run',lambda *a,**k:(0,''))
    monkeypatch.setattr(delete,'_remove_dedicated_certificate',lambda d:(cert,'certificate removed' if cert else 'certificate already absent'))
    monkeypatch.setattr(InstanceInventory,'rescan',lambda *a:0)
    result=delete.delete_instance_artifacts(cfg,root=str(root),delete_files=True,delete_db=True,delete_vhost=True,yes=True)
    for key,present in zip(('folder','database','database_user','vhost'),bits):
        assert result['resources'][key]['decision'] == ('deleted' if present else 'already_absent')
    assert result['resources']['certificates']['decisions']['selected.example.invalid'] == ('deleted' if cert else 'already_absent')
    assert result['status'] != 'partial_error'
    assert not root.exists() and not sql.db and not sql.hosts
    assert neighbor.read_bytes()==b'unchanged'


@pytest.mark.parametrize('grants,decision',[
    ('GRANT SELECT ON `selected_db`.* TO `chosen`@`localhost`\nGRANT SELECT ON `neighbor`.* TO `chosen`@`localhost`','preserved_shared'),
    ('GRANT SELECT ON *.* TO `chosen`@`localhost`','preserved_shared'),
    ('GRANT `role`@`%` TO `chosen`@`localhost`','preserved_unknown'),
    ('GRANT PROXY ON `other`@`%` TO `chosen`@`localhost`','preserved_shared'),
    ('','preserved_unknown'),
])
def test_shared_or_unknown_account_does_not_block_other_resources(tmp_path,grants,decision):
    plan=make_plan(tmp_path/'root')
    sql=SQLFixture(grants=grants)
    cfg=SimpleNamespace(state_db_path=str(tmp_path/'state.sqlite'))
    with InstanceInventory(cfg.state_db_path): pass
    # Use the real host-row parser with the fake SQL boundary.
    with patch.object(delete,'_mysql_exec',sql):
        result=database.cleanup(cfg,plan,sql,delete._quote_sql,delete._quote_ident,delete._managed_db_user_hosts)
    assert result['database']=='deleted'
    assert result['database_user']==decision
    assert sql.hosts=={'localhost'}
    assert not any(statement.startswith('DROP USER') for statement,_ in sql.calls)


def test_grant_patterns_and_routine_scope():
    assert database.grant_scope('GRANT SELECT ON `selected_db`.* TO x','selected_db')=='preserved_unknown'
    assert database.grant_scope(r'GRANT SELECT ON `selected\_db`.* TO x','selected_db')=='exclusive'
    assert database.grant_scope('GRANT EXECUTE ON PROCEDURE `neighbor`.`routine` TO x','selected_db')=='preserved_shared'
    assert database.grant_scope('REVOKE SELECT ON `neighbor`.* FROM x','selected_db')=='preserved_unknown'


def test_new_grant_before_drop_preserves_user(tmp_path):
    plan=make_plan(tmp_path/'root'); sql=SQLFixture()
    cfg=SimpleNamespace(state_db_path=str(tmp_path/'state.sqlite'))
    with InstanceInventory(cfg.state_db_path): pass
    def execute(statement,**kwargs):
        out=sql(statement,**kwargs)
        if statement.startswith('DROP DATABASE'):
            sql.grants='GRANT SELECT ON `neighbor`.* TO x'
        return out
    with patch.object(delete,'_mysql_exec',execute):
        result=database.cleanup(cfg,plan,execute,delete._quote_sql,delete._quote_ident,delete._managed_db_user_hosts)
    assert result['database']=='deleted' and result['database_user']=='preserved_shared'
    assert sql.hosts


def test_registered_neighbor_user_or_db_preserved(tmp_path):
    plan=make_plan(tmp_path/'root');sql=SQLFixture()
    cfg=SimpleNamespace(state_db_path=str(tmp_path/'state.sqlite'))
    with InstanceInventory(cfg.state_db_path) as inv:
        inv.conn.execute("INSERT INTO instances(name,root,console_path,source,updated_at,db_host,db_port,db_name,db_user) VALUES(?,?,?,?,?,?,?,?,?)",
            ('neighbor',str(tmp_path/'neighbor'),'unused','manual',1,'localhost',3306,'selected_db','chosen'))
        inv.conn.commit()
    with patch.object(delete,'_mysql_exec',sql):
        result=database.cleanup(cfg,plan,sql,delete._quote_sql,delete._quote_ident,delete._managed_db_user_hosts)
    assert result['database']==result['database_user']=='preserved_shared'
    assert sql.db and sql.hosts


def test_unknown_endpoint_never_uses_default_socket(tmp_path):
    plan=make_plan(tmp_path/'root');plan.db_host='';calls=[]
    result=database.cleanup(SimpleNamespace(),plan,lambda *a,**k:calls.append(a),delete._quote_sql,delete._quote_ident,lambda *a,**k:[])
    assert result['database']==result['database_user']=='preserved_unknown' and calls==[]


def test_missing_folder_cached_legacy_identity_db_facts_need_no_password(tmp_path, monkeypatch):
    root=tmp_path/'already-removed'; cfg=SimpleNamespace(state_db_path=str(tmp_path/'state.sqlite'))
    uid='adea3633-a71f-4a5b-98f5-719484835574';domain='selected.example.invalid'
    with InstanceInventory(cfg.state_db_path) as inv:
        inv.add_or_update_manual(name=domain, root=str(root), console_path=str(root/'bin/console'),local_php_path=None,
            mautic_major=7,db_host=None,db_port=None,db_name=None,db_user=None,db_password=None,db_table_prefix=None)
        inv.conn.execute('UPDATE instances SET source=?,primary_domain=?,db_host=?,db_port=?,db_name=?,db_user=?,instance_uid=?',
            ('artifact',domain,'localhost',3306,'actual_source_db','actual_source_user',domain));inv.conn.commit()
    monkeypatch.setattr(delete,'_safe_root',lambda value:Path(value))
    monkeypatch.setattr(delete,'_nginx_candidates',lambda *a:[])
    plan=delete.build_delete_plan(cfg=cfg,root=str(root),domains=[domain],instance_uid=uid,instance_state='artifact',delete_files=True,delete_db=True)
    assert plan.db_name=='actual_source_db' and plan.db_user=='actual_source_user'
    assert plan.db_password=='' and plan.instance_code==''
    assert plan.identity_evidence['status']=='matched'
    with pytest.raises(RuntimeError,match='conflicts'):
        delete.build_delete_plan(cfg=cfg,root=str(root),domains=[domain],instance_uid=uid,delete_db=True,db_name='db_00008')


def test_mysql_endpoint_is_explicit_tcp_even_for_localhost(monkeypatch):
    calls=[]
    monkeypatch.setattr(delete,'_mysql_bin',lambda:'/fixture/mysql')
    monkeypatch.setattr(delete,'_run',lambda argv,**kw:(calls.append(argv) or (0,'')))
    delete._mysql_exec('SELECT 1',host='localhost',port='3307')
    assert calls[0][4:9]==['--protocol=TCP','-h','localhost','-P','3307']


def test_certificate_archive_only_is_not_reported_absent(tmp_path, monkeypatch):
    domain='selected.example.invalid'
    (tmp_path/'archive'/domain).mkdir(parents=True)
    monkeypatch.setattr(delete,'_LETSENCRYPT_LIVE',tmp_path/'live')
    monkeypatch.setattr(delete,'_LETSENCRYPT_RENEWAL',tmp_path/'renewal')
    monkeypatch.setattr(delete,'_run',lambda *a,**k:(1,'unavailable'))
    changed,message=delete._remove_dedicated_certificate(domain)
    assert not changed and 'preserved' in message and 'already absent' not in message
    assert (tmp_path/'archive'/domain).is_dir()


def test_global_mandatory_role_keeps_account(tmp_path):
    plan=make_plan(tmp_path/'root');sql=SQLFixture()
    cfg=SimpleNamespace(state_db_path=str(tmp_path/'state.sqlite'))
    with InstanceInventory(cfg.state_db_path): pass
    def execute(statement,**kwargs):
        if statement == "SHOW VARIABLES LIKE 'mandatory_roles'": return 'mandatory_roles\tglobal_role'
        return sql(statement,**kwargs)
    with patch.object(delete,'_mysql_exec',execute):
        result=database.cleanup(cfg,plan,execute,delete._quote_sql,delete._quote_ident,delete._managed_db_user_hosts)
    assert result['database']=='deleted' and result['database_user']=='preserved_unknown'
    assert sql.hosts


def test_local_admin_fallback_requires_same_server_observed_via_selected_endpoint(tmp_path):
    plan=make_plan(tmp_path/'root');plan.db_password='private-fixture-only'
    cfg=SimpleNamespace(state_db_path=str(tmp_path/'state.sqlite'))
    with InstanceInventory(cfg.state_db_path): pass
    for mismatch in (False,True):
        sql=SQLFixture()
        def execute(statement,**kwargs):
            if statement.startswith('SELECT @@hostname'):
                return ('other' if mismatch and not kwargs else 'mysql')+'\t3306\t/run/mysql.sock\t1\t8.4.13'
            if kwargs.get('host') and statement=='SHOW GRANTS': raise RuntimeError('tcp admin unavailable')
            return sql(statement,**(kwargs if kwargs.get('host') else {'host':plan.db_host,'port':plan.db_port}))
        with patch.object(delete,'_mysql_exec',execute):
            result=database.cleanup(cfg,plan,execute,delete._quote_sql,delete._quote_ident,delete._managed_db_user_hosts)
        if mismatch:
            assert result['database']==result['database_user']=='preserved_unknown'
            assert not any(statement.startswith('DROP') for statement,_ in sql.calls)
        else:
            assert result['database']==result['database_user']=='deleted'


@pytest.mark.parametrize('public',[None,'GRANT SELECT ON `neighbor`.* TO PUBLIC','GRANT USAGE ON *.* TO PUBLIC'])
def test_implicit_mariadb_public_role_is_checked(tmp_path,public):
    cfg=SimpleNamespace(state_db_path=str(tmp_path/'state.sqlite'))
    with InstanceInventory(cfg.state_db_path): pass
    plan=make_plan(tmp_path/'root');sql=SQLFixture()
    def execute(statement,**kwargs):
        if statement=='SELECT @@version':return '10.11.14-MariaDB'
        if statement=='SHOW GRANTS FOR PUBLIC':
            if public is None:raise RuntimeError('unreadable public role')
            return public
        return sql(statement,**kwargs)
    with patch.object(delete,'_mysql_exec',execute):
        result=database.cleanup(cfg,plan,execute,delete._quote_sql,delete._quote_ident,delete._managed_db_user_hosts)
    assert result['database']=='deleted'
    assert result['database_user']==('deleted' if public and 'USAGE' in public else 'preserved_unknown' if public is None else 'preserved_shared')


def test_unknown_source_db_never_uses_explicit_name_as_ownership(tmp_path):
    plan=make_plan(tmp_path/'root');plan.database_evidence={'source':'unknown'};calls=[]
    result=database.cleanup(SimpleNamespace(),plan,lambda *a,**k:calls.append(a),delete._quote_sql,delete._quote_ident,lambda *a,**k:[])
    assert result['database']==result['database_user']=='preserved_unknown' and calls==[]


def test_root_appearing_after_plan_is_not_deleted(tmp_path,monkeypatch):
    root=tmp_path/'new-registration';plan=make_plan(root);plan.root_present_at_plan=False
    root.mkdir();(root/'new').write_text('preserve')
    monkeypatch.setattr(delete,'build_delete_plan',lambda **k:plan)
    monkeypatch.setattr(delete.os,'geteuid',lambda:0)
    with pytest.raises(RuntimeError,match='root changed'):
        delete.delete_instance_artifacts(SimpleNamespace(),root=str(root),delete_files=True,yes=True)
    assert (root/'new').read_text()=='preserve'
