"""Opt-in disposable DB regression; invoke explicitly with pytest on this file.

MCD_EMPTY_FIELDS_DATABASE_CONFIG must name a private connection JSON belonging
only to a disposable sandbox. Each test creates/removes its own separate schema.
"""
import json
import os
from pathlib import Path
from uuid import uuid4

import pymysql
import pytest

from mcd_agent.db import MauticDB
from mcd_agent.models import DBConfig
from mcd_agent.empty_leads_cleanup import delete_empty_leads_safely


@pytest.fixture
def fixture():
    settings = json.loads(Path(os.environ['MCD_EMPTY_FIELDS_DATABASE_CONFIG']).read_text())
    schema = 'mcd_empty_fields_' + uuid4().hex
    settings.update(autocommit=True, cursorclass=pymysql.cursors.DictCursor)
    admin = pymysql.connect(**settings)
    with admin.cursor() as cur:
        cur.execute('CREATE DATABASE ' + schema)
    settings['database'] = schema
    connect = lambda: pymysql.connect(**settings)
    db = MauticDB(DBConfig(settings['host'], settings.get('port', 3306), schema, settings['user'], settings['password'], 'fixture_'))
    db._connect = connect
    try:
        with connect() as conn, conn.cursor() as cur:
            cur.execute('CREATE TABLE fixture_leads (id INT PRIMARY KEY, email VARCHAR(80), mobile VARCHAR(80), company VARCHAR(80), job_title VARCHAR(80), score INT, date_added DATETIME) ENGINE=InnoDB')
            rows = [
                (1,None,None,None,'',None,'2026-01-01'),
                (2,'','','',None,None,'2026-01-01'),
                (3,'keep','','','',None,'2026-01-01'),
                (4,'','keep','','',None,'2026-01-01'),
                (5,'','','keep','',None,'2026-01-01'),
                (6,'','','','keep',None,'2026-01-01'),
                (7,'','',' ','',None,'2026-01-01'),
                (8,'','','','',0,'2026-01-01'),
                (9,'','','','',None,'2026-12-02'),
                (10,'','','','',None,'2026-12-01'),
            ]
            cur.executemany('INSERT INTO fixture_leads VALUES (%s,%s,%s,%s,%s,%s,%s)',rows)
            cur.execute('CREATE TABLE neighbor (id INT PRIMARY KEY)')
            cur.execute('INSERT INTO neighbor VALUES (1)')
        def ids():
            with connect() as conn, conn.cursor() as cur:
                cur.execute('SELECT id FROM fixture_leads ORDER BY id')
                return {row['id'] for row in cur.fetchall()}
        yield db, connect, ids
        with connect() as conn, conn.cursor() as cur:
            cur.execute('SELECT COUNT(*) AS n FROM neighbor')
            assert cur.fetchone()['n'] == 1
    finally:
        with admin.cursor() as cur:
            cur.execute('DROP DATABASE ' + schema)
        admin.close()


@pytest.mark.parametrize('mode,deleted', [('both_null',{1,2,8}),('email_null',{1,2,4,8}),('mobile_null',{1,2,3,8}),('',{1,2,3,4,8}),('none',{1,2,3,4,8})])
def test_actual_and_modes_age_and_exact_rows(fixture, mode, deleted):
    db, _, ids = fixture
    result = delete_empty_leads_safely(db, '/disposable', mode=mode, required_empty_fields=['company','job_title'], batch_size=100, cutoff_utc='2026-12-01 00:00:00')
    assert ids() == set(range(1,11)) - deleted
    assert result['total_deleted'] == result['selected_total'] == len(deleted)
    assert result['lock_scope'] == 'database_advisory_batch'


def test_numeric_zero_is_nonempty_and_batch_size_is_bounded(fixture):
    db, _, ids = fixture
    result = delete_empty_leads_safely(db, '/disposable', mode='', required_empty_fields=['company','job_title','score'], batch_size=1, cutoff_utc=None)
    assert result['total_deleted'] == 1 and ids() == set(range(2,11))
    result = delete_empty_leads_safely(db, '/disposable', mode='', required_empty_fields=['company','job_title','score'], batch_size=100, cutoff_utc=None)
    assert ids() == {5,6,7,8}
    assert result['total_deleted'] == 5


@pytest.mark.parametrize('fields', [['missing'],['company` OR 1=1 --'],None,'company'])
def test_bad_or_missing_selector_preserves_all_rows_and_releases_lock(fixture, fields):
    db, _, ids = fixture
    with pytest.raises(ValueError):
        delete_empty_leads_safely(db, '/disposable', mode='', required_empty_fields=fields, batch_size=100, cutoff_utc=None)
    assert ids() == set(range(1,11))
    lock = db.try_acquire_empty_leads_cleanup_lock()
    assert lock is not None
    db.release_empty_leads_cleanup_lock(lock)
