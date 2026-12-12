"""Reconcile a verified removed Mautic placement in the existing inventory.

This never deletes application resources and never records deletion tombstones.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping
from uuid import UUID

from mcd_agent.inventory import InstanceInventory
from mcd_agent.instance_identity import read_instance_identity, read_instance_state


def _root(value: object) -> str:
    if not isinstance(value, str) or not value or '\x00' in value:
        raise ValueError('deleted_placement_root_invalid')
    path = Path(value)
    if not path.is_absolute() or path == Path('/') or '..' in path.parts:
        raise ValueError('deleted_placement_root_invalid')
    return str(path)


def _same_root(value: object, selected: str) -> bool:
    try:
        return _root(value) == selected
    except ValueError:
        return False


def _uid(value: object) -> str:
    return str(value or '').strip().split('@', 1)[0].lower()


def _domain(value: object) -> str:
    return str(value or '').strip().lower().rstrip('.')


def _uuid(value: str) -> bool:
    try:
        UUID(value)
        return True
    except (ValueError, TypeError):
        return False


def capture_inventory(cfg: Any) -> list[dict[str, Any]]:
    """Capture pre-execution row generations, without database credentials."""
    with InstanceInventory(str(cfg.state_db_path)) as inventory:
        rows = [dict(row) for row in inventory.conn.execute(
            'SELECT id,instance_uid,instance_code,root,primary_domain,domains_json,source,updated_at FROM instances')]
    for row in rows:
        row['identity_uid'] = ''
        row['identity_conflict'] = False
        try:
            identity = read_instance_identity(row['root'])
            state = read_instance_state(row['root'])
            identities = {_uid(value.get('instance_uid')) for value in (identity, state) if value and value.get('instance_uid')}
            row['identity_conflict'] = len(identities) > 1
            row['identity_uid'] = next(iter(identities)) if len(identities) == 1 else ''
        except (OSError, ValueError, TypeError):
            row['identity_conflict'] = True
    return rows


def _matches(row: Mapping[str, Any], instance_uid: str, domain: str) -> bool:
    if row.get('identity_conflict'):
        return False
    observed = _uid(row.get('instance_uid'))
    identity = _uid(row.get('identity_uid'))
    if instance_uid and ((identity and identity != instance_uid)
                         or (_uuid(observed) and observed != instance_uid)):
        return False
    try:
        domains = {_domain(value) for value in json.loads(row.get('domains_json') or '[]')}
    except (ValueError, TypeError):
        return False
    domains.add(_domain(row.get('primary_domain')))
    if domain and any(domains) and domain not in domains:
        return False
    if not instance_uid or observed == instance_uid or identity == instance_uid:
        return True
    # A verified executable may report the MCC UUID while old inventory still
    # has the domain UID. Domain/root must both match; another UUID never does.
    return bool(domain and not _uuid(observed) and observed == domain)


def reconcile_deleted_root(cfg: Any, *, before: list[dict[str, Any]], root: str,
                           instance_uid: str, domain: str = '', push: bool = True) -> dict[str, Any]:
    selected_root, selected_uid, selected_domain = _root(root), _uid(instance_uid), _domain(domain)
    path = Path(selected_root)
    if path.exists() or path.is_symlink():
        return {'status': 'pending', 'reason': 'deleted_placement_root_still_present', 'removed': 0}
    candidates = [row for row in before if _same_root(row['root'], selected_root)]
    if any(not _matches(row, selected_uid, selected_domain) for row in candidates):
        return {'status': 'pending', 'reason': 'deleted_placement_binding_mismatch', 'removed': 0}
    removed = []
    with InstanceInventory(str(cfg.state_db_path)) as inventory:
        with inventory._db_lock, inventory.conn:
            inventory.conn.execute('BEGIN IMMEDIATE')
            if path.exists() or path.is_symlink():
                return {'status': 'pending', 'reason': 'deleted_placement_root_still_present', 'removed': 0}
            for row in candidates:
                current = inventory.conn.execute('SELECT * FROM instances WHERE id=?', (row['id'],)).fetchone()
                if current is None:
                    continue
                if any(current[key] != row[key] for key in ('root','instance_uid','instance_code','primary_domain','domains_json','source','updated_at')):
                    return {'status': 'pending', 'reason': 'deleted_placement_generation_changed', 'removed': 0}
            # Refuse a replacement row even if it has exactly the same UID/root.
            ids = {row['id'] for row in candidates}
            for current in inventory.conn.execute('SELECT id,root FROM instances'):
                if _same_root(current['root'], selected_root) and current['id'] not in ids:
                    return {'status': 'pending', 'reason': 'deleted_placement_generation_changed', 'removed': 0}
            for row in candidates:
                cursor = inventory.conn.execute(
                    'DELETE FROM instances WHERE id=? AND root=? AND instance_uid IS ? AND updated_at IS ? AND source=?',
                    (row['id'], row['root'], row['instance_uid'], row['updated_at'], row['source']))
                if cursor.rowcount:
                    removed.append(str(row.get('instance_uid') or ''))
    # The placement is gone even if transport is unavailable; the next ordinary
    # state push reads the same durable inventory and cannot resurrect this row.
    if not push:
        return {'status': 'ok', 'removed': len(removed), 'removed_inventory_uids': removed}
    from mcd_agent.state_push import push_state_now
    try:
        ok, _message = push_state_now(cfg, include_signals=False)
    except Exception:
        ok = False
    return {'status': 'ok' if ok else 'pending', 'reason': '' if ok else 'deleted_placement_state_push_pending',
            'root': selected_root, 'instance_uid': instance_uid, 'removed': len(removed),
            'removed_inventory_uids': removed, 'state_push_delivered': bool(ok)}

