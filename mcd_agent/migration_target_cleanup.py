"""Native 1.6 cleanup of one proven, unfinished migration attempt."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
from pathlib import Path
import re
from typing import Any

from mcd_agent.migration_target_operation import atomic_marker_write, target_operation_binding

SCHEMA = 'mcd-instance-migration-target-cleanup-v1'
LOCAL_USERS = {'localhost', '127.0.0.1'}


class CleanupRejected(RuntimeError):
    pass


def _reject(condition: bool, code: str) -> None:
    if condition:
        raise CleanupRejected(code)


def _read(path: Path) -> dict[str, Any]:
    _reject(path.is_symlink() or not path.is_file() or path.stat().st_size > 65536,
            'target_cleanup_ownership_missing')
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise CleanupRejected('target_cleanup_ownership_missing') from exc
    _reject(not isinstance(value, dict), 'target_cleanup_ownership_missing')
    return value


def _observe(m, target: Path, database: str, user: str) -> dict[str, Any]:
    hosts = str(m._mysql_exec('SELECT Host FROM mysql.user WHERE User=' + m._quote_sql(user) + ' ORDER BY Host LIMIT 128', timeout_sec=5) or '').splitlines()
    return {'root_exists': target.exists() or target.is_symlink(),
            'database_exists': m._target_db_exists(database),
            'database_user_hosts': sorted(set(x.strip() for x in hosts if x.strip()))}


def _native_guards(cfg, m, target: Path, binding: dict[str, Any]) -> bool:
    """Reject live targets/shared DBs; return whether the DB user is shared."""
    from mcd_agent.discovery import discover_mautic
    from mcd_agent.inventory import InstanceInventory
    from mcd_agent.localphp import parse_local_php
    from mcd_agent.maintenance_mode import focused_running_observation
    inventory = InstanceInventory(cfg.state_db_path)
    try:
        instances = list(inventory.list_all_instances())
    finally:
        inventory.close()
    _reject(any(str(i.root) == str(target) for i in instances), 'target_cleanup_active')
    status = focused_running_observation(cfg, str(target))
    counts = status.get('running_tasks')
    _reject(status.get('running_observation_complete') is not True or status.get('drained') is not True
            or not isinstance(counts, dict) or set(counts) != {'tracked', 'external', 'sql'}
            or any(type(v) is not int or v != 0 for v in counts.values()), 'target_cleanup_busy')
    for path in m.NGINX_SITES_ENABLED.iterdir() if m.NGINX_SITES_ENABLED.is_dir() else []:
        if path.is_file():
            _reject(path.stat().st_size > 1024 * 1024, 'target_cleanup_ownership_unproven')
            text = path.read_text(encoding='utf-8')
            _reject(re.search(re.escape(str(target)) + r"(?=[/\s;'\"}])", text) is not None,
                    'target_cleanup_active')
    instances += discover_mautic(cfg.discovery_roots, cfg.exclude_path_contains,
                                cfg.supported_mautic_majors, cfg.custom_instances)
    server_port = str(m._mysql_exec('SELECT @@port', timeout_sec=5) or '').strip()
    _reject(not server_port.isdigit(), 'target_cleanup_ownership_unproven')
    shared_user = False
    seen = set()
    for inst in instances:
        root = str(Path(inst.root).resolve())
        if root == str(target) or root in seen:
            continue
        seen.add(root)
        path = getattr(inst, 'local_php_path', None) or str(m._local_php_path(Path(root)))
        local = parse_local_php(path)
        _reject(not local.get('db_name') or not local.get('db_user'), 'target_cleanup_ownership_unproven')
        if not m._is_local_db_host(local.get('db_host')):
            # Never conflate an unknown remote endpoint with the local server.
            _reject(local['db_name'] == binding['target_db_name'] or local['db_user'] == binding['target_db_user'],
                    'target_cleanup_ownership_unproven')
            continue
        if str(local.get('db_port') or 3306) != server_port:
            continue
        _reject(local['db_name'] == binding['target_db_name'], 'target_cleanup_shared_database')
        shared_user |= local['db_user'] == binding['target_db_user']
    return shared_user


def _user_has_other_grants(m, user: str, host: str, database: str) -> bool:
    raw = str(m._mysql_exec('SHOW GRANTS FOR ' + m._quote_sql(user) + '@' + m._quote_sql(host), timeout_sec=5) or '')
    if not raw.strip():
        raise CleanupRejected('target_cleanup_ownership_unproven')
    for line in raw.splitlines():
        match = re.match(r'^GRANT (.+?) ON (.+?) TO ', line, re.I)
        _reject(match is None, 'target_cleanup_ownership_unproven')
        permissions, scope = match.groups()
        if permissions.upper() == 'USAGE' and scope == '*.*':
            continue
        if scope in {database + '.*', '`' + database + '`.*'}:
            continue
        return True
    return False


@contextmanager
def _job_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    _reject(path.parent.is_symlink(), 'target_cleanup_binding_invalid')
    with path.open('a') as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise CleanupRejected('target_cleanup_busy') from exc
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def cleanup_migration_target(cfg, *, operation_id: str, instance_uid: str,
                             instance_code: str, target_root: str,
                             domains_json: str, target_db_name: str,
                             target_db_user: str) -> dict[str, Any]:
    from mcd_agent import instance_migrate as m
    unknown = {'root_exists': None, 'database_exists': None, 'database_user_hosts': None}
    result = {'schema': SCHEMA, 'ok': False, 'phase': 'target_cleanup_failed',
              'run_id': operation_id, 'instance_uid': instance_uid, 'instance_code': instance_code,
              'target_root': target_root, 'domains': [], 'target_db_name': target_db_name,
              'target_db_user': target_db_user, 'scope': 'instance', 'neighbors_affected': False,
              'mutation_started': False, 'partial_cleanup': False, 'idempotent_replay': False,
              'before': dict(unknown), 'after': dict(unknown),
              'cleanup': {'root': 'not_attempted', 'database': 'not_attempted', 'user': 'not_attempted'},
              'error_code': '', 'reason': ''}
    receipt_path = None
    admitted = False
    try:
        target = Path(target_root)
        _reject(not target.is_absolute() or str(target.resolve()) != str(target) or target.is_symlink(),
                'target_cleanup_binding_invalid')
        result['before']['root_exists'] = target.exists()
        domains = m._json_domains(domains_json)
        result['domains'] = domains
        binding = target_operation_binding(operation_id=operation_id, target=target, domains=domains,
                                            instance_uid=instance_uid, instance_code=instance_code,
                                            target_db_name=target_db_name, target_db_user=target_db_user)
        _reject(target != m._canonical_migration_target(domains, instance_code), 'target_cleanup_binding_invalid')
        m._assert_safe_target_wipe_path(target)
        directory = Path(getattr(cfg, 'mcd_install_dir', '/opt/mcd')) / 'var' / 'migrations' / operation_id
        _reject(directory.resolve() != directory, 'target_cleanup_binding_invalid')
        receipt_path = directory / 'target-cleanup-receipt.json'
        if not target.exists():
            previous = _read(receipt_path)
            _reject(previous.get('schema') != SCHEMA or previous.get('ok') is not True
                    or previous.get('phase') != 'target_cleaned', 'target_cleanup_ownership_missing')
            for k, value in binding.items():
                _reject(previous.get('run_id' if k == 'operation_id' else k) != value,
                        'target_cleanup_ownership_mismatch')
            current = _observe(m, target, target_db_name, target_db_user)
            _reject(current['root_exists'] or current['database_exists']
                    or current['database_user_hosts'] != previous['after']['database_user_hosts'],
                    'target_cleanup_ownership_mismatch')
            result.update(ok=True, phase='target_cleaned', idempotent_replay=True,
                          before=current, after=current, cleanup=previous['cleanup'])
            return result
        marker = _read(m._migration_target_marker(target))
        _reject(marker.get('schema') != 'mcd-instance-migration-target-v1', 'target_cleanup_ownership_missing')
        for k, value in binding.items():
            _reject(marker.get(k) != value, 'target_cleanup_ownership_mismatch')
        _reject(marker.get('phase') in {'target_prepared', 'target_tls_verified', 'complete', 'finalized'},
                'target_cleanup_finalized')
        _reject(marker.get('state') not in {'in_progress', 'failed'}
                or marker.get('phase', '') not in {None, '', 'receiving', 'importing'}, 'target_cleanup_finalized')
        _reject(marker.get('target_root_created') is not True, 'target_cleanup_ownership_unproven')
        with _job_lock(directory / 'target-cleanup.lock'):
            shared = _native_guards(cfg, m, target, binding)
            before = _observe(m, target, target_db_name, target_db_user)
            result['before'] = before
            _reject(before['database_exists'] and marker.get('database_created') is not True,
                    'target_cleanup_ownership_unproven')
            created = marker.get('database_user_created_hosts', [])
            preexisting = marker.get('database_user_preexisting_hosts', [])
            _reject(not isinstance(created, list) or not isinstance(preexisting, list)
                    or any(not isinstance(x, str) for x in created + preexisting)
                    or len(set(created)) != len(created) or len(set(preexisting)) != len(preexisting)
                    or bool(set(created) & set(preexisting)) or not set(created) <= LOCAL_USERS,
                    'target_cleanup_ownership_unproven')
            _reject(not set(before['database_user_hosts']) <= set(created) | set(preexisting),
                    'target_cleanup_ownership_unproven')
            _reject(bool(m._target_db_blocker_ids(target_db_name)), 'target_cleanup_busy')
            if not shared:
                shared = any(_user_has_other_grants(m, target_db_user, h, target_db_name)
                             for h in created if h in before['database_user_hosts'])
            admitted = True
            if before['database_exists']:
                result['mutation_started'] = True
                m._mysql_exec('DROP DATABASE IF EXISTS ' + m._quote_ident(target_db_name), timeout_sec=20)
                result['cleanup']['database'] = 'removed'
            else:
                result['cleanup']['database'] = 'already_absent'
            if not before['database_user_hosts']:
                result['cleanup']['user'] = 'already_absent'
            elif shared:
                result['cleanup']['user'] = 'preserved_shared'
            else:
                for host in created:
                    if host in before['database_user_hosts']:
                        result['mutation_started'] = True
                        m._mysql_exec('DROP USER IF EXISTS ' + m._quote_sql(target_db_user) + '@' + m._quote_sql(host), timeout_sec=5)
                result['cleanup']['user'] = 'preserved_preexisting' if set(preexisting) & set(before['database_user_hosts']) else 'removed'
            _reject(_read(m._migration_target_marker(target)) != marker, 'target_cleanup_ownership_mismatch')
            result['mutation_started'] = True
            m._remove_exact_migration_target(target, domains=domains, instance_uid=instance_uid, instance_code=instance_code)
            result['cleanup']['root'] = 'removed'
            after = _observe(m, target, target_db_name, target_db_user)
            result['after'] = after
            _reject(after['root_exists'] or after['database_exists']
                    or (not shared and bool(set(after['database_user_hosts']) & set(created))),
                    'target_cleanup_failed')
            result.update(ok=True, phase='target_cleaned')
            atomic_marker_write(receipt_path, result)
            return result
    except Exception as exc:
        code = str(exc) if isinstance(exc, CleanupRejected) else 'target_cleanup_failed'
        if isinstance(exc, ValueError) and str(exc).startswith('target_cleanup_'):
            code = str(exc)
        result.update(error_code=code, reason=code)
        if not result['mutation_started']:
            result['after'] = dict(result['before'])
        if result['mutation_started']:
            result['partial_cleanup'] = True
            try:
                result['after'] = _observe(m, Path(target_root), target_db_name, target_db_user)
            except Exception:
                pass
        if admitted and receipt_path is not None:
            try:
                atomic_marker_write(receipt_path, result)
            except OSError:
                pass
        return result
