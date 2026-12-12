import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from mcd_agent import mysql_profile_next_start as mode
from mcd_agent import service_profiles as profiles


@pytest.fixture
def environment(tmp_path, monkeypatch):
    directory = tmp_path / 'conf.d'
    directory.mkdir()
    datadir = tmp_path / 'data'
    datadir.mkdir()
    binary = tmp_path / 'mysqld'
    binary.write_text('fixture, never executed')
    binary.chmod(0o755)
    state = {'engine': 'mysql', 'version': '8.4.13', 'invalid': False, 'override': {}, 'persisted_load': True, 'calls': []}
    profile = {'apply_mode': 'next_start', 'engine': 'mysql', 'engine_version': '8.4.13',
               'innodb_buffer_pool_size_mb': 128, 'innodb_log_buffer_size_mb': 8,
               'innodb_io_capacity': 1000, 'innodb_io_capacity_max': 2000,
               'innodb_flush_method': 'O_DIRECT', 'innodb_read_io_threads': 4, 'innodb_write_io_threads': 4,
               'tmp_table_size_mb': 16, 'max_heap_table_size_mb': 16, 'max_allowed_packet_mb': 8,
               'skip_name_resolve': True, 'log_queries_not_using_indexes': False}
    path = directory / '99-mcd-hw.cnf'
    cfg = SimpleNamespace(cluster_id='', mcc_url='https://qa.invalid', mcc_token='synthetic-not-a-secret')
    def run(argv, **kwargs):
        state['calls'].append(list(argv))
        assert argv[0] == str(binary) or argv[:2] == ['systemctl', 'cat'], argv
        assert not any(token in {'reload', 'restart', 'start', 'stop', '-e'} for token in argv), argv
        rc, output = 0, ''
        if '--version' in argv:
            output = f"mysqld Ver {state['version']} {state['engine']} server"
        elif '--validate-config' in argv:
            rc = 1 if state['invalid'] else 0
        elif '--help' in argv:
            text = path.read_text() if path.exists() else ''
            values = {}
            for line in text.splitlines():
                if '=' in line and not line.startswith('#'):
                    key, value = line.split('=', 1)
                    values[key.strip()] = value.strip()
            values.update(state['override'])
            output = '\n'.join(f'{key.replace("_", "-")} {value}' for key, value in values.items())
            output += f'\ndatadir {datadir}\npersisted-globals-load {"TRUE" if state["persisted_load"] else "FALSE"}\nprivate-option super-secret-fixture\n'
        return SimpleNamespace(returncode=rc, stdout=output, stderr='private-parser-diagnostic' if rc else '')
    monkeypatch.setattr(mode, '_DIRS', (directory,))
    monkeypatch.setattr(mode.shutil, 'which', lambda name: str(binary) if name in {'mysqld', 'mariadbd'} else None)
    monkeypatch.setattr(mode.os, 'geteuid', lambda: 0)
    monkeypatch.setattr(mode.subprocess, 'run', run)
    monkeypatch.setattr(profiles, '_mysql_galera_config_detected', lambda: False)
    monkeypatch.setattr(profiles, '_apply_mysql_dynamic_profile', Mock(side_effect=AssertionError('SQL forbidden')))
    return cfg, profile, path, datadir, state


@pytest.mark.parametrize('engine,version', [('mysql','8.4.13'),('percona','8.0.36'),('mariadb','10.11.19')])
def test_write_validated_pending_without_sql_or_service_actions(environment, engine, version):
    cfg, profile, path, datadir, state = environment
    state.update(engine=engine, version=version)
    profile.update(engine=engine, engine_version=version)
    result = profiles.apply_mysql_profile(cfg, profile)
    assert result['status'] == 'pending', result
    assert path.is_file()
    assert result['desired']['config_sha256'] == mode.hashlib.sha256(path.read_bytes()).hexdigest()
    assert result['validation']['status'] == 'valid'
    assert result['effective'] == {'status':'unverified','values':None,'observed_at':None,'proof':None}
    assert result['pending'] == {'required':True,'reason':'awaiting_next_start'}
    assert all(result[key] is False for key in ('runtime_changed','sql_runtime_set','reload_requested','restart_requested'))
    assert 'super-secret' not in json.dumps(result)
    assert 'private-parser-diagnostic' not in json.dumps(result)
    profiles._apply_mysql_dynamic_profile.assert_not_called()
    before = path.read_bytes()
    second = profiles.apply_mysql_profile(cfg, profile)
    assert second['status'] == 'pending' and second['changed_files'] == []
    assert path.read_bytes() == before


def test_dry_run_writes_nothing(environment):
    cfg, profile, path, _, state = environment
    result = profiles.apply_mysql_profile(cfg, profile, dry_run=True)
    assert result['status'] == 'planned'
    assert not path.exists()
    assert result['validation']['status'] == 'not_run'
    assert not any('--help' in call or '--validate-config' in call for call in state['calls'])


@pytest.mark.parametrize('invalid,override', [(True,{}),(False,{'innodb_io_capacity':'99'})])
def test_validation_failure_restores_exact_owned_file_and_permissions(environment, invalid, override):
    cfg, profile, path, _, state = environment
    original = mode._HEADER + '\n[mysqld]\nmax_connections=10\n'
    path.write_text(original)
    path.chmod(0o640)
    state.update(invalid=invalid, override=override)
    result = profiles.apply_mysql_profile(cfg, profile)
    assert result['status'] == 'error'
    assert result['rollback']['status'] == 'restored'
    assert path.read_text() == original
    assert path.stat().st_mode & 0o777 == 0o640
    assert not list(path.parent.glob('.mcd-mysql-*'))


@pytest.mark.parametrize('change', [
    {'apply_mode':'next-start'}, {'apply_mode':None}, {'engine_version':'8.4.12'},
    {'innodb_flush_log_at_trx_commit':0}, {'innodb_flush_log_at_timeout':10},
    {'sync_binlog':0}, {'log_bin':False}, {'innodb_read_io_threads':65},
    {'innodb_write_io_threads':True}, {'innodb_flush_method':'nosync'},
    {'unknown_key':1}, {'dropin_filename':'../unowned.cnf'}, {'dropin_filename':'.hidden.cnf'},
])
def test_invalid_policy_never_changes_files(environment, change):
    cfg, profile, path, _, state = environment
    profile.update(change)
    result = profiles.apply_mysql_profile(cfg, profile)
    assert result['status'] == 'error'
    assert not path.exists()
    profiles._apply_mysql_dynamic_profile.assert_not_called()


@pytest.mark.parametrize('engine,version', [('mysql','5.7.44'),('mysql','9.0.1'),('mariadb','10.4.34'),('mariadb','12.0.1')])
def test_unverified_parser_version_is_rejected(environment, engine, version):
    cfg, profile, path, _, state = environment
    state.update(engine=engine, version=version)
    profile.update(engine=engine, engine_version=version)
    result = profiles.apply_mysql_profile(cfg, profile)
    assert result['status'] == 'error' and not path.exists()


def test_mariadb_never_silently_ignores_mysql_redo_option(environment):
    cfg, profile, path, _, state = environment
    state.update(engine='mariadb', version='10.11.19')
    profile.update(engine='mariadb', engine_version='10.11.19', innodb_redo_log_capacity_mb=1024)
    result = profiles.apply_mysql_profile(cfg, profile)
    assert result['reason'] == 'mysql_profile_redo_capacity_unsupported'
    assert not path.exists()


@pytest.mark.parametrize('contents,conflict', [
    ({'Version':1,'mysql_server':{'innodb_io_capacity':{'Value':'99'}}},True),
    ({'Version':1,'mysql_server':{'mysql_server_static_options':{'innodb_io_capacity':{'Value':'99'}}}},True),
    ({'Version':2,'mysql_static_variables':{'innodb_io_capacity':{'Value':'99'}},'mysql_dynamic_variables':{}},True),
    ({'Version':2,'mysql_static_variables':{},'mysql_dynamic_variables':{'innodb_log_buffer_size':{'Value':'2147483648'}}},True),
    ({'Version':2,'mysql_static_variables':{},'mysql_dynamic_variables':{'innodb_io_capacity':{'Value':'1000'},'innodb_flush_log_at_timeout':{'Value':'1'}}},False),
    ({'Version':3,'mysql_server':{}},True), ({'Version':2,'unknown':{}},True),
])
def test_persisted_precedence_is_read_only_and_selected_key_bound(environment, contents, conflict):
    cfg, profile, path, datadir, state = environment
    persisted = datadir / 'mysqld-auto.cnf'
    persisted.write_text(json.dumps(contents))
    raw = persisted.read_bytes()
    result = profiles.apply_mysql_profile(cfg, profile)
    assert result['status'] == ('error' if conflict else 'pending'), result
    assert path.exists() is not conflict
    assert persisted.read_bytes() == raw
    if conflict:
        assert result['validation']['persisted']['status'] in {'conflict','unverified'}


def test_disabled_persisted_loading_does_not_read_irrelevant_file(environment):
    cfg, profile, path, datadir, state = environment
    (datadir/'mysqld-auto.cnf').write_text('not JSON')
    state['persisted_load'] = False
    result = profiles.apply_mysql_profile(cfg, profile)
    assert result['status'] == 'pending'
    assert result['validation']['persisted']['status'] == 'disabled'


def test_symlink_persisted_file_and_unowned_dropin_fail_closed(environment):
    cfg, profile, path, datadir, state = environment
    foreign = datadir/'foreign.json'
    foreign.write_text('{"Version":1,"mysql_server":{}}')
    (datadir/'mysqld-auto.cnf').symlink_to(foreign)
    result = profiles.apply_mysql_profile(cfg, profile)
    assert result['status'] == 'error' and not path.exists()
    path.write_text('[mysqld]\nmax_connections=99\n')
    result = profiles.apply_mysql_profile(cfg, profile)
    assert result['reason'] == 'mysql_profile_dropin_unowned'
    assert path.read_text() == '[mysqld]\nmax_connections=99\n'


@pytest.mark.parametrize('profile,automatic,expected', [
    ({'apply_mode':'next_start'},True,False), ({},True,True),
    ({'apply_mode':'next_start'},False,True),
])
def test_automatic_write_uses_one_fetched_policy_and_keeps_legacy_advisory(monkeypatch, profile, automatic, expected):
    cfg = SimpleNamespace(cluster_id='')
    monkeypatch.setattr(profiles, '_cluster_db_maintenance_guard', lambda *args,**kwargs: None)
    fetch = Mock(return_value={'status':'ok','profile':profile})
    apply = Mock(return_value={'status':'pending' if not expected else 'planned'})
    monkeypatch.setattr(profiles, 'fetch_service_profile', fetch)
    monkeypatch.setattr(profiles, 'apply_mysql_profile', apply)
    result = profiles.service_profiles_apply_once(cfg, component='mysql', dry_run=True, automatic_next_start=automatic)
    assert result['status'] == 'ok'
    fetch.assert_called_once()
    apply.assert_called_once_with(cfg, profile, dry_run=expected)


def test_fetch_advertises_actual_implementation_and_observed_server_facts(environment, monkeypatch):
    cfg, profile, _, _, state = environment
    monkeypatch.setattr(profiles,'resolve_agent_identity', lambda cfg: {'effective_hostname':'qa','effective_mcc_host_name':'qa'})
    from mcd_agent import hardware_profile
    monkeypatch.setattr(hardware_profile,'read_memory_kib',lambda:16*1024*1024)
    monkeypatch.setattr(mode.os,'cpu_count',lambda:8)
    monkeypatch.setattr(mode.os,'statvfs',lambda path:SimpleNamespace(f_bavail=8192,f_frsize=1024*1024))
    post = Mock(return_value={'status':'ok','profile':profile})
    monkeypatch.setattr(profiles,'_post_json',post)
    profiles.fetch_mysql_profile(cfg)
    payload = post.call_args.args[1]
    assert payload['service_profile_capabilities'] == [mode.CAPABILITY]
    assert payload['mysql_runtime_facts'] == {'engine':'mysql','engine_version':'8.4.13','storage_kind':'unknown','cpu_count':8,'ram_mb':16384,'datadir_free_mb':8192}
    assert any('--help' in call for call in state['calls'])


def test_state_push_metadata_is_cache_only(monkeypatch):
    from mcd_agent.state_push import _mysql_profile_next_start_state
    monkeypatch.setattr(mode,'collect_runtime_facts', Mock(side_effect=AssertionError('no probes')))
    receipt={'schema':'mcd-mysql-profile-apply-v1','status':'pending','effective':{'status':'unverified'}}
    store=SimpleNamespace(get_runtime_sync=lambda key:receipt)
    assert _mysql_profile_next_start_state(store) == {'capabilities':[mode.CAPABILITY],'last_apply':receipt}


def test_partial_policy_does_not_invent_legacy_default_values(environment):
    cfg, profile, path, _, state = environment
    profile = {key:profile[key] for key in ('apply_mode','engine','engine_version','innodb_io_capacity')}
    result=profiles.apply_mysql_profile(cfg, profile)
    assert result['status']=='pending', result
    assert result['desired']['values']=={'innodb_io_capacity':1000}
    assert 'innodb_buffer_pool_size' not in path.read_text()


@pytest.mark.parametrize('bad_datadir', ['', 'relative/path', '/missing-fixture-db-path'])
def test_free_space_never_uses_guessed_root_filesystem(environment, monkeypatch, bad_datadir):
    cfg, profile, _, _, state = environment
    original=mode._run
    def run(argv):
        if '--help' in argv:
            return SimpleNamespace(returncode=0,stdout='datadir '+bad_datadir+'\n',stderr='')
        return original(argv)
    monkeypatch.setattr(mode,'_run',run)
    monkeypatch.setattr(mode.os,'statvfs',Mock(side_effect=AssertionError('no guessed filesystem')))
    facts=mode.collect_runtime_facts()
    assert 'datadir_free_mb' not in facts
    mode.os.statvfs.assert_not_called()
