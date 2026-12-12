"""Native 1.6 scoped database cleanup; unknown ownership preserves resources."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Callable

from mcd_agent.inventory import InstanceInventory


def grant_scope(lines: str, database: str, *, partial_revokes: bool = False) -> str:
    """Classify SHOW GRANTS without exposing authentication clauses to receipts."""
    seen = False
    for raw in lines.splitlines():
        line = raw.strip()
        if not line:
            continue
        seen = True
        match = re.fullmatch(r"GRANT (.+?) ON (.+?) TO .+", line, re.I)
        if not match:
            return 'preserved_unknown'  # role, REVOKE, unknown dialect
        privileges, target = match.groups()
        if privileges.upper() == 'PROXY':
            return 'preserved_shared'
        if target == '*.*':
            if privileges.upper() != 'USAGE':
                return 'preserved_shared'
            continue
        # A schema, table or routine grant must be bound to the exact database.
        scope = re.fullmatch(r'(?:PROCEDURE |FUNCTION )?`((?:``|[^`])+)`\.(?:\*|`(?:``|[^`])+`)', target, re.I)
        if not scope:
            return 'preserved_unknown'
        pattern = scope.group(1).replace('``', '`')
        literal = ''
        pos = 0
        while pos < len(pattern):
            char = pattern[pos]
            if char == '\\':
                pos += 1
                if pos >= len(pattern):
                    return 'preserved_unknown'
                char = pattern[pos]
            elif char in '_%' and not partial_revokes:
                return 'preserved_unknown'
            literal += char
            pos += 1
        if literal != database:
            return 'preserved_shared'
    return 'exclusive' if seen else 'preserved_unknown'


def consumer_scope(cfg: Any, plan: Any) -> dict[str, str]:
    status = {'database': 'exclusive', 'database_user': 'exclusive'}
    try:
        with InstanceInventory(str(cfg.state_db_path)) as inv:
            rows = inv.conn.execute('SELECT root,db_host,db_port,db_name,db_user FROM instances').fetchall()
        for row in rows:
            if str(Path(row['root'])) == str(plan.root):
                continue
            if not all(row[key] for key in ('db_host','db_port','db_name','db_user')):
                for key in status:
                    if status[key] == 'exclusive':
                        status[key] = 'preserved_unknown'
                continue
            # Alias differences do not prove a separate server or consumer.
            if row['db_name'] == plan.db_name:
                status['database'] = 'preserved_shared'
            if row['db_user'] == plan.db_user:
                status['database_user'] = 'preserved_shared'
    except Exception:
        status = {key: 'preserved_unknown' for key in status}
    return status


def cleanup(cfg: Any, plan: Any, execute: Callable[..., str], quote: Callable[[str], str],
            ident: Callable[[str], str], hosts: Callable[..., list[str]]) -> dict[str, Any]:
    """All SQL uses the selected local endpoint; never a guessed default socket."""
    result: dict[str, Any] = {'database': 'preserved_unknown', 'database_user': 'preserved_unknown',
                              'user_hosts': [], 'remaining_hosts': []}
    if getattr(plan,'database_evidence',{}).get('source') == 'unknown':
        return result
    if (not plan.db_host or str(plan.db_host).lower() not in {'localhost','127.0.0.1','::1'}
            or not str(plan.db_port).isdigit() or not 1 <= int(plan.db_port) <= 65535):
        return result
    endpoint = {'host': plan.db_host, 'port': str(plan.db_port)}
    socket_identity = None
    identity_query = 'SELECT @@hostname,@@port,@@socket,@@server_id,@@version'
    def sql(statement: str) -> str:
        if socket_identity is not None and execute(identity_query).strip() != socket_identity:
            raise RuntimeError('database endpoint changed')
        return execute(statement, **endpoint)
    consumers = consumer_scope(cfg, plan)
    try:
        try:
            current_grants = sql('SHOW GRANTS')
        except Exception:
            # Keep the existing local privileged connection only when a read
            # through the selected endpoint proves it is the very same server.
            if not plan.db_user or not plan.db_password:
                return result
            remote = execute(identity_query, **endpoint, user=plan.db_user, password=plan.db_password).strip()
            local = execute(identity_query).strip()
            parts = remote.split('\t')
            if (remote != local or len(parts) != 5 or parts[1] != str(plan.db_port)
                    or not Path(parts[2]).is_absolute()):
                return result
            socket_identity = local
            endpoint = {}
            current_grants = sql('SHOW GRANTS')
        global_select = any(re.match(r'GRANT (?:ALL PRIVILEGES|[^\n]*\bSELECT\b[^\n]*) ON \*\.\* TO ', line, re.I)
                            for line in current_grants.splitlines())
        if not global_select or any(line.upper().startswith('REVOKE ') for line in current_grants.splitlines()):
            return result
    except Exception:
        return result
    # Inspect before DROP DATABASE so removing its grants cannot conceal sharing.
    try:
        account_hosts = hosts(plan.db_user, **endpoint) if plan.db_user else None
        result['user_hosts'] = list(account_hosts or [])
        result['remaining_hosts'] = list(account_hosts or [])
        try:
            partial = sql('SELECT @@GLOBAL.partial_revokes').strip().upper() in {'1','ON'}
        except Exception:
            partial = False
        def ownership(account_host: str) -> str:
            decision = grant_scope(sql(f'SHOW GRANTS FOR {quote(plan.db_user)}@{quote(account_host)}'),
                                   plan.db_name, partial_revokes=partial)
            if decision != 'exclusive':
                return decision
            # Live sessions using another database are positive sharing evidence.
            sessions = sql('SELECT DISTINCT COALESCE(DB,\'<unselected>\') FROM information_schema.PROCESSLIST '
                           f'WHERE USER={quote(plan.db_user)}')
            for database in sessions.splitlines():
                if not database.strip() or database.strip() == '<unselected>':
                    return 'preserved_unknown'
                if database.strip() != plan.db_name:
                    return 'preserved_shared'
            return 'exclusive'
        mandatory = sql("SHOW VARIABLES LIKE 'mandatory_roles'").strip()
        mandatory_unknown = bool(mandatory and mandatory != 'mandatory_roles')
        version = sql('SELECT @@version').strip()
        public_decision = 'exclusive'
        if not version:
            public_decision = 'preserved_unknown'
        elif 'mariadb' in version.lower():
            # PUBLIC is inherited by every user, including accounts whose own
            # SHOW GRANTS only lists the selected DB. No role expansion/repair.
            public_decision = grant_scope(sql('SHOW GRANTS FOR PUBLIC'), plan.db_name,
                                          partial_revokes=partial)
        decisions = {host: ownership(host) for host in account_hosts or []}
        if mandatory_unknown or public_decision != 'exclusive':
            decisions = {host: public_decision if public_decision != 'exclusive' else 'preserved_unknown' for host in decisions}
        user_decision = ('already_absent' if account_hosts == [] else
                         'preserved_shared' if 'preserved_shared' in decisions.values() else
                         'preserved_unknown' if not decisions or 'preserved_unknown' in decisions.values() else
                         consumers['database_user'])
    except Exception:
        account_hosts, decisions, user_decision = None, {}, 'preserved_unknown'
    # A user being shared does not prevent deletion of a uniquely selected DB.
    if plan.db_name:
        try:
            exists = sql('SELECT SCHEMA_NAME FROM information_schema.SCHEMATA '
                         f'WHERE SCHEMA_NAME={quote(plan.db_name)}').splitlines()
        except Exception:
            exists = None
        if exists == []:
            result['database'] = 'already_absent'
        elif exists == [plan.db_name] and consumers['database'] == 'exclusive':
            try:
                sql(f'DROP DATABASE IF EXISTS {ident(plan.db_name)}')
                remaining = sql('SELECT SCHEMA_NAME FROM information_schema.SCHEMATA '
                                f'WHERE SCHEMA_NAME={quote(plan.db_name)}').strip()
                result['database'] = 'deleted' if not remaining else 'error'
            except Exception:
                result['database'] = 'error'
        elif exists is not None:
            result['database'] = consumers['database'] if consumers['database'] != 'exclusive' else 'preserved_unknown'
    if user_decision == 'exclusive':
        # Recheck the complete account set and all grants immediately before DROP.
        try:
            if hosts(plan.db_user, **endpoint) != account_hosts:
                user_decision = 'preserved_unknown'
            else:
                # Recheck implicit roles too, so a new PUBLIC/global role cannot
                # appear between schema removal and account cleanup.
                fresh_mandatory = sql("SHOW VARIABLES LIKE 'mandatory_roles'").strip()
                fresh_public = (grant_scope(sql('SHOW GRANTS FOR PUBLIC'), plan.db_name, partial_revokes=partial)
                                if 'mariadb' in version.lower() else 'exclusive')
                fresh = [ownership(host) for host in account_hosts]
                if (fresh_mandatory and fresh_mandatory != 'mandatory_roles') or fresh_public != 'exclusive':
                    fresh.append('preserved_shared' if fresh_public == 'preserved_shared' else 'preserved_unknown')
                user_decision = ('preserved_shared' if 'preserved_shared' in fresh else
                                 'preserved_unknown' if any(value != 'exclusive' for value in fresh) else 'exclusive')
            if user_decision == 'exclusive':
                for account_host in account_hosts:
                    sql(f'DROP USER IF EXISTS {quote(plan.db_user)}@{quote(account_host)}')
                remaining = hosts(plan.db_user, **endpoint)
                result['remaining_hosts'] = remaining
                user_decision = 'error' if remaining else 'deleted'
        except Exception:
            user_decision = 'error'
    result['database_user'] = user_decision
    return result
