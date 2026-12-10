"""Explicit native regression using clones of disposable Mautic DB schemas."""
import json
import os
from pathlib import Path
from uuid import uuid4

import pymysql
import pytest
from mcd_agent import contact_field_metadata_report as metadata
from mcd_agent.models import DBConfig, MauticInstall
from test_contact_field_metadata_state import Store, pusher_fixture


@pytest.fixture
def native():
    settings=json.loads(Path(os.environ['MCD_CONTACT_METADATA_DATABASE_CONFIG']).read_text())
    source=settings.pop('source_database')
    settings.update(autocommit=True,cursorclass=pymysql.cursors.DictCursor)
    admin=pymysql.connect(**settings)
    schema='mcd_contact_metadata_'+uuid4().hex
    with admin.cursor() as cur:
        cur.execute('SHOW TABLES FROM `'+source+'`')
        names=[next(iter(row.values())) for row in cur.fetchall()]
        fields=next(name for name in names if name.endswith('lead_fields'))
        leads=fields[:-len('lead_fields')]+'leads'
        for name in [source,fields,leads]: metadata.MauticDB._safe_table(name)
        cur.execute(f'SELECT COUNT(*) AS n FROM `{source}`.`{fields}`')
        original=cur.fetchone()['n']
        cur.execute('CREATE DATABASE '+schema)
        cur.execute(f'CREATE TABLE `{schema}`.fixture_lead_fields LIKE `{source}`.`{fields}`')
        cur.execute(f'CREATE TABLE `{schema}`.fixture_leads LIKE `{source}`.`{leads}`')
        cur.execute(f'INSERT INTO `{schema}`.fixture_lead_fields SELECT * FROM `{source}`.`{fields}`')
    def connect(): return pymysql.connect(**settings,database=schema)
    config=DBConfig(settings['host'],3306,schema,settings['user'],settings['password'],'fixture_')
    inst=MauticInstall('native','native','/fixture','/fixture/bin/console',db=config)
    def add_field():
        with connect() as conn, conn.cursor() as cur:
            cur.execute('ALTER TABLE fixture_leads ADD native_new_custom VARCHAR(80) NULL')
            cur.execute('SHOW COLUMNS FROM fixture_lead_fields')
            columns=[row['Field'] for row in cur.fetchall() if row['Field']!='id']
            for col in columns: metadata.MauticDB._safe_column(col)
            expressions=[]
            for col in columns:
                expressions.append({'alias':"'native_new_custom'",'label':"'Native new custom'",'is_fixed':'0','object':"'lead'",'type':"'text'"}.get(col,'`'+col+'`'))
            cur.execute('INSERT INTO fixture_lead_fields ('+','.join('`'+col+'`' for col in columns)+') SELECT '+','.join(expressions)+' FROM fixture_lead_fields WHERE alias=\'email\' LIMIT 1')
            assert cur.rowcount==1
    try:
        yield inst,connect,add_field
        with admin.cursor() as cur:
            cur.execute(f'SELECT COUNT(*) AS n FROM `{source}`.`{fields}`')
            assert cur.fetchone()['n']==original
    finally:
        with admin.cursor() as cur: cur.execute('DROP DATABASE '+schema)
        admin.close()


def test_new_mautic_contact_field_in_next_ordinary_state_push(native,tmp_path,monkeypatch):
    inst,connect,add=native
    from mcd_agent.daemon import TaskStore
    store=TaskStore(str(tmp_path/"state.db"))
    pusher=pusher_fixture(tmp_path,monkeypatch,store)
    a=pusher.build_payload(installs=[inst],profile_name='fixture',now_ts=100,include_signals=False)['instances'][0]['contact_field_metadata']
    assert a['status']=='ok' and a['complete'] and a['fields']
    assert all(row['object'] in ('lead',None) for row in a['fields'])
    add()
    b=pusher.build_payload(installs=[inst],profile_name='fixture',now_ts=160,include_signals=False)['instances'][0]['contact_field_metadata']
    assert b['status']=='ok' and b['field_count']==a['field_count']+1
    field=next(row for row in b['fields'] if row['alias']=='native_new_custom')
    assert field['classification']=='custom' and field['storage_type']=='varchar'
    assert 'default_value' not in field and 'properties' not in field
    store.close()


def test_native_failure_preserves_last_known_and_recovers(native):
    inst,connect,_=native
    store=Store()
    a=metadata.observe(inst,store,now_ts=100,interval_sec=60)
    assert a['status']=='ok'
    with connect() as conn,conn.cursor() as cur: cur.execute('RENAME TABLE fixture_lead_fields TO hidden_fields')
    b=metadata.observe(inst,store,now_ts=160,interval_sec=60)
    assert b['status']=='error' and not b['complete'] and b['last_known'] and b['fields']==a['fields']
    assert 'hidden_fields' not in str(b['errors'])
    with connect() as conn,conn.cursor() as cur: cur.execute('RENAME TABLE hidden_fields TO fixture_lead_fields')
    c=metadata.observe(inst,store,now_ts=220,interval_sec=60)
    assert c['status']=='ok' and c['complete'] and c['fields']==a['fields']


def test_native_successful_empty_is_authoritative_empty(native):
    inst,connect,_=native
    with connect() as conn,conn.cursor() as cur: cur.execute('DELETE FROM fixture_lead_fields')
    a=metadata.observe(inst,Store(),now_ts=100,interval_sec=60)
    assert a['status']=='ok' and a['complete'] and a['field_count']==0 and a['fields']==[]
