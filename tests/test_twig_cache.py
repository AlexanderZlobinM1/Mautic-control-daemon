from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import io
import json
import os
from pathlib import Path
import sys
from uuid import uuid4

import pytest

from mcd_agent import cli
from mcd_agent.api import MCDAPIService
from mcd_agent.enrollment import EnrollmentResult
from mcd_agent.models import MauticInstall
from mcd_agent.operation_support import collect_operation_support
from mcd_mautic_queue_provider import filesystem, queue, twig_cache
from mcd_mautic_queue_provider.state import HybridTaskStore
from mcd_scheduler_core.model import COMMAND_SEPARATOR
from mcd_agent.daemon import TaskStore
from mcd_agent.state_backend import _install_mysql_schema, _mysql_conn, mysql_state_table_names
from test_mcd_api import _config
from test_operation_support import instance_fixture


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def _layout(project, *, split=False, tmp_path=None):
    application = project / 'docroot' if split else project
    _write(project / 'bin/console', '')
    (application / 'plugins').mkdir(parents=True)
    _write(application / 'app/config/config_prod.php',
           "<?php $container->loadFromExtension('twig', ['cache' => '%env(resolve:MAUTIC_TWIG_CACHE_DIR)%']);")
    core = application / 'app/bundles/CoreBundle'
    _write(core / 'Loader/EnvVars/TwigEnvVars.php',
           "<?php $tmpPath = $config->get('tmp_path'); $envVars->set('MAUTIC_TWIG_CACHE_DIR', $tmpPath.'/twig');")
    _write(core / 'Config/config.php', "<?php return ['tmp_path' => '%kernel.project_dir%/var/tmp'];")
    _write(project / 'config/local.php', "<?php $parameters = [\n"
           "// 'tmp_path' => '/shared/do-not-touch',\n"
           + (f"'tmp_path' => '{tmp_path}',\n" if tmp_path else '') + "];\n")
    return application


@pytest.mark.parametrize('split', [False, True])
def test_clears_only_twig_directory_contents_on_recognized_layout(tmp_path, split):
    project = tmp_path / 'mautic'
    application = _layout(project, split=split, tmp_path='%kernel.project_dir%/var/private-temp' if split else None)
    temp = project / ('var/private-temp' if split else 'var/tmp')
    compiled = _write(temp / 'twig/aa/compiled.php', '<?php fixture')
    deep = _write(temp / 'twig/bb/another.php', '<?php fixture')
    sentinel = _write(temp / 'other.php', 'keep')
    prod = _write(project / 'var/cache/prod/pool.php', 'keep')
    outside = _write(tmp_path / 'another-instance/keep.php', 'keep')
    (temp / 'twig/escape').symlink_to(outside.parent, target_is_directory=True)
    assert twig_cache.clear_twig_cache(str(application), 'host') == 3
    assert (temp / 'twig').is_dir() and list((temp / 'twig').iterdir()) == []
    assert not compiled.exists() and not deep.exists()
    assert [item.read_text() for item in (sentinel, prod, outside)] == ['keep'] * 3
    assert twig_cache.clear_twig_cache(str(project), 'host') == 0


@pytest.mark.parametrize('invalid', ['outside', 'root-symlink', 'override', 'docker', 'ambiguous-local'])
def test_fails_closed_outside_verified_twig_layout(tmp_path, invalid):
    project = tmp_path / 'mautic'
    outside = _write(tmp_path / 'shared/twig/keep.php', 'keep')
    _layout(project, tmp_path=str(outside.parent.parent) if invalid == 'outside' else None)
    if invalid == 'root-symlink':
        (project / 'var/tmp').mkdir(parents=True)
        (project / 'var/tmp/twig').symlink_to(outside.parent, target_is_directory=True)
    if invalid == 'override':
        _write(project / '.env.prod.local', 'MAUTIC_TWIG_CACHE_DIR=/shared/twig')
    if invalid == 'ambiguous-local':
        _write(project / 'app/config/local.php', '<?php $parameters = [];')
    runtime = 'docker' if invalid == 'docker' else 'host'
    with pytest.raises(ValueError, match='twig_cache_'):
        twig_cache.clear_twig_cache(str(project), runtime)
    assert outside.read_text() == 'keep'


def test_builtin_twig_report_does_not_inspect_instance_cache_layout(tmp_path):
    cfg, root = instance_fixture(tmp_path)
    _, neighbor = instance_fixture(tmp_path, uid='neighbor')
    _layout(root)
    _layout(neighbor)
    _write(neighbor / 'config/config_override.php', '<?php /* custom */')
    before = Path(cfg.state_db_path).read_bytes()
    report = collect_operation_support(cfg, operation=twig_cache.OPERATION_ID, instance_uid='selected', scenarios=[])
    row, = report['operations']
    assert row['operation_id'] == 'mautic-cache:twig'
    assert row['command']['tokens'] == ['cache:twig']
    assert row['command']['fixed_arguments'] == ['--instance-uid', 'selected']
    neighbor_report = collect_operation_support(cfg, operation=twig_cache.OPERATION_ID, instance_uid='neighbor', scenarios=[])
    assert [row['operation_id'] for row in neighbor_report['operations']] == [twig_cache.OPERATION_ID]
    assert Path(cfg.state_db_path).read_bytes() == before
    assert not (root / 'var').exists()


@pytest.mark.parametrize('database', ['sqlite', 'hybrid-fallback', 'mysql'])
def test_cli_and_registered_api_run_identical_twig_worker_and_read_receipts(monkeypatch, tmp_path, capsys, database):
    cfg = _config(tmp_path)
    cfg.command_timeout_sec = 60
    cfg.mautic_run_as_user = 'fixture-user'
    cfg.state_backend = 'sqlite' if database == 'sqlite' else 'mysql_hybrid'
    if database == 'hybrid-fallback':
        cfg.state_mysql_host, cfg.state_mysql_user, cfg.state_mysql_password = 'localhost', 'root', ''
    elif database == 'mysql':
        port = os.getenv('MCD_BOUND_QUEUE_MYSQL_PORT')
        if port is None:
            pytest.skip('requires disposable MySQL fixture')
        cfg.state_mysql_host, cfg.state_mysql_user = '127.0.0.1', 'mcd_fixture'
        cfg.state_mysql_port, cfg.state_mysql_password = int(port), os.environ['MCD_BOUND_QUEUE_MYSQL_PASSWORD']
        cfg.state_mysql_database = 'mcd_bound_queue_fixture'
        cfg.state_mysql_table_prefix = f'q_{uuid4().hex[:10]}_'
        with _mysql_conn(cfg) as connection:
            _install_mysql_schema(cfg, connection)
    Path(cfg.config_file_path).touch()
    root = tmp_path / 'mautic'
    _layout(root, split=True)
    local_config = root / 'config/local.php'
    local_config.write_text(local_config.read_text() + '\n/* ' + 'saved setting ' * 14000 + ' */\n')
    assert local_config.stat().st_size > 128 * 1024
    install = MauticInstall(name='fixture', root=str(root), console_path=str(root / 'bin/console'),
                            instance_uid='instance-0042', runtime='host', source='fixture')
    for module in ('mcd_agent.mautic_local_context', 'mcd_mautic_queue_provider.queue', 'mcd_mautic_queue_provider.filesystem'):
        monkeypatch.setattr(f'{module}.load_cached_install', lambda *_args, **_kw: install)
    monkeypatch.setattr(queue, 'instance_maintenance_paused', lambda *_: False)
    monkeypatch.setattr(filesystem, 'instance_maintenance_paused', lambda *_: False)
    monkeypatch.setattr(filesystem, 'load_config', lambda *_a, **_kw: cfg)
    monkeypatch.setattr(cli, 'load_config', lambda *_a, **_kw: cfg)
    monkeypatch.setattr(cli.os, 'geteuid', lambda: 0)
    monkeypatch.setattr(cli, '_select_instance_for_ops', lambda *_a, **_kw: install)
    service = MCDAPIService(cfg)
    service.credentials.install_registration(EnrollmentResult('registration', 'host-1', 'agent-1', 5,
        'https://agent.example/api/v1/agent', 'enrolled', 'https://mcc.example', 'state'), 'fixture-token')
    headers = {'Authorization': 'Bearer fixture-token'}
    _, capabilities = service.request('GET', '/api/v1/agent/capabilities', headers=headers)
    assert 'cache-twig-clear' in capabilities['api_capabilities']['mautic_tasks']
    payload = {'task': 'cache-twig-clear', 'arguments': {}}
    body = {'schema': 'mcd-agent-operation-request-v1', 'operation': 'mautic-task', 'operation_id': 'twig-api',
            'idempotency_key': 'twig-api', 'scope': {'host_uid': 'host-1', 'instance_uid': install.instance_uid}, 'input': payload}
    bad = {**body, 'operation_id': 'twig-invalid', 'idempotency_key': 'twig-invalid',
           'input': {**payload, 'arguments': {'path': '/outside'}}}
    assert service.request('POST', '/api/v1/agent/operations', headers=headers, body=bad)[0] == 422
    # Admission requires the UID binding, even when the cache layout has not
    # been inspected. The worker resolves and validates the path at execution.
    override = _write(root / 'config/config_override.php', '<?php /* transient override */')
    assert service.request('POST', '/api/v1/agent/operations', headers=headers, body=body)[0] == 202
    override.unlink()
    assert service.request('POST', '/api/v1/agent/operations', headers=headers, body=body)[1]['status'] == 'queued'
    monkeypatch.setattr(sys, 'argv', ['mcd-cli', 'cache:twig', '--instance-uid', install.instance_uid, '--operation-id', 'twig-cli'])
    assert cli.main() == 0
    assert json.loads(capsys.readouterr().out)['status'] == 'queued'
    monkeypatch.setattr(sys, 'stdin', io.StringIO(json.dumps(payload)))
    monkeypatch.setattr(sys, 'argv', ['mcd-cli', 'operations', 'run', '--action', 'mautic-task', '--input-stdin', '--execute',
                                      '--instance', install.instance_uid, '--operation-id', 'twig-dispatch-cli'])
    assert cli.main() == 0
    assert json.loads(capsys.readouterr().out)['status'] == 'queued'
    other_cache = _write(root / 'var/cache/prod/container.php', 'keep')
    with closing(TaskStore(cfg.state_db_path, cfg)) as store:
        rows = store.pending_manual_requests(str(root))
        assert len(rows) == 3 and {row['task_type'] for row in rows} == {'cache_twig'}
        commands = {row['command_str'] for row in rows}
        assert len(commands) == 1
        argv = commands.pop().split(COMMAND_SEPARATOR)[4:]
        for row in rows:
            file = _write(root / 'var/tmp/twig/aa/compiled.php', '<?php fixture')
            store.mark_manual_request_launched(row['id'], 'worker-fixture')
            assert filesystem.main(argv) == 0
            assert not file.exists() and other_cache.read_text() == 'keep'
            store.finish_manual_request(row['id'], 'done')
    capsys.readouterr()
    assert service.request('GET', '/api/v1/agent/receipts/twig-api', headers=headers)[1]['status'] == 'succeeded'
    for opid in ('twig-cli', 'twig-dispatch-cli'):
        monkeypatch.setattr(sys, 'argv', ['mcd-cli', 'operations', 'status', '--operation-id', opid])
        assert cli.main() == 0
        assert json.loads(capsys.readouterr().out)['status'] == 'succeeded'

    if database == 'mysql':
        with _mysql_conn(cfg) as connection, connection.cursor() as cursor:
            table = mysql_state_table_names(cfg)['manual_requests']
            cursor.execute(f"SELECT host_name, status FROM `{table}` ORDER BY id")
            assert len(rows := cursor.fetchall()) == 3 and {row['status'] for row in rows} == {'done'}
        request = dict(root=str(root), task_type='cache_twig', entity_id=None, command_str='fixture',
                       timeout_sec=60, subject_id=install.instance_uid, request_key='same-bound-request')

        def enqueue_once():
            with closing(HybridTaskStore(cfg.state_db_path, cfg, migrate=False)) as store:
                return store.enqueue_bound_request(**request)

        with ThreadPoolExecutor(max_workers=5) as pool:
            assert len(set(pool.map(lambda _: enqueue_once(), range(10)))) == 1
        with closing(HybridTaskStore(cfg.state_db_path, cfg, migrate=False)) as store:
            with pytest.raises(ValueError, match='manual_request_binding_mismatch'):
                store.enqueue_bound_request(**{**request, 'subject_id': 'another-instance'})
            pending, = store.pending_manual_requests(str(root))
            assert pending['request_instance_uid'] == install.instance_uid
