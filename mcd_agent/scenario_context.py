"""Observed instance context providers for catalog-declared scenarios."""

from __future__ import annotations

from pathlib import Path
import json
import os
from uuid import UUID
from typing import Any

from mcd_agent.scenario_rules import ScenarioRulesError


def required_provider_fields(rules: Any) -> set[str]:
    expressions = rules.get("context", {}).get("bindings", {}).values()
    # The command runtime supplies its own config path before registration.
    fields = {part.split(".")[-1] for expression in expressions for part in expression.split("|")
              if part.split(".")[0] in {"selected_instance", "runtime"} and part != "runtime.config_file"}
    fields.update(condition["from"].split(".")[-1]
                  for condition in (rules.get("applicability") or {}).get("conditions", []))
    if any(part.startswith("target_resolver.") for expression in expressions for part in expression.split("|")):
        fields.update({"source_version", "install_type"})
    return fields


def _normalize_runtime_executable(value: Any) -> str:
    """Return the verified non-symlink path for a configured executable.

    Scenario rules deliberately reject symlink paths at the final typed argv
    boundary.  Host configuration commonly points at an alternatives link
    (for example ``/usr/bin/php``), so resolve that one observed executable
    before binding it.  Relative command names remain unchanged for the
    existing PATH-based configuration contract; absolute paths must resolve
    to an existing regular executable file and otherwise fail closed.
    """
    raw = str(value or "").strip()
    if not raw or not Path(raw).is_absolute():
        return raw
    path = Path(raw)
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise ScenarioRulesError("scenario_context_runtime_executable_invalid") from exc
    if not resolved.is_file() or not os.access(resolved, os.X_OK):
        raise ScenarioRulesError("scenario_context_runtime_executable_invalid")
    return resolved.as_posix()


def provide(config: Any, instance_uid: str, *, required_fields: set[str] | None = None,
            include_retired: bool = False, expected_root: str | None = None,
            expected_domain: str | None = None) -> dict[str, Any]:
    from mcd_agent.instance_uid import canonical_instance_uid
    from mcd_agent.inventory import InstanceInventory
    from mcd_agent.mautic_version_cache import read_cached_mautic_version
    from mcd_agent.host_identity import resolve_agent_identity

    required = required_fields if required_fields is not None else {"source_version", "health_url"}
    instance_uid = canonical_instance_uid(instance_uid)

    from mcd_agent.instance_identity import read_instance_identity, read_instance_state, read_retired_instance_record
    from types import SimpleNamespace
    inventory = InstanceInventory(str(config.state_db_path), read_only=True)
    try:
        cached = inventory.list_all_instances() if include_retired else inventory.list_instances()
        databases = {}
        if include_retired or required & {"database_name", "database_user", "database_host", "database_port", "database_consumers_json"}:
            databases = {str(row["root"]): {"host": row["db_host"], "port": row["db_port"],
                         "name": row["db_name"], "user": row["db_user"]}
                         for row in inventory.conn.execute("SELECT root,db_host,db_port,db_name,db_user FROM instances")}
    finally:
        inventory.close()
    if include_retired and expected_root and not any(str(getattr(item, "root", "")) == str(expected_root) for item in cached):
        local_record = read_retired_instance_record(expected_root)
        if local_record is not None:
            cached.append(SimpleNamespace(
                instance_uid=local_record["instance_uid"],
                instance_code=local_record.get("instance_code"),
                name=local_record.get("primary_domain"),
                root=local_record["root"],
                primary_domain=local_record.get("primary_domain"),
                domains=[local_record.get("primary_domain")],
                install_type=local_record.get("install_type"),
                runtime_user=None,
                runtime_php_bin=None,
                mautic_context=None,
                db=None,
            ))
    if include_retired:
        if (not isinstance(expected_root, str) or not Path(expected_root).is_absolute()
                or Path(expected_root) == Path('/') or '..' in Path(expected_root).parts or Path(expected_root).is_symlink()
                or not isinstance(expected_domain, str) or not expected_domain.strip()):
            raise ScenarioRulesError("scenario_context_instance_locator_invalid")
        expected_domain = expected_domain.strip().lower().rstrip('.')
        matches = []
        for item in cached:
            if str(Path(item.root)) != str(Path(expected_root)):
                continue
            observed_domain = str(item.primary_domain or '').lower().rstrip('.')
            uid = canonical_instance_uid(str(item.instance_uid or ''))
            for marker in (read_instance_identity(item.root), read_instance_state(item.root)):
                if marker and str(marker.get('primary_domain') or expected_domain).lower().rstrip('.') != expected_domain:
                    raise ScenarioRulesError('scenario_context_instance_domain_conflict')
                if marker and canonical_instance_uid(marker['instance_uid']) != instance_uid:
                    raise ScenarioRulesError('scenario_context_instance_identity_conflict')
            if observed_domain and observed_domain != expected_domain:
                raise ScenarioRulesError("scenario_context_instance_domain_conflict")
            if uid != instance_uid:
                try:
                    UUID(uid)
                except ValueError:
                    if uid != expected_domain:
                        raise ScenarioRulesError("scenario_context_instance_alias_unproven")
                else:
                    raise ScenarioRulesError("scenario_context_instance_identity_conflict")
            matches.append(item)
    else:
        matches = [item for item in cached if canonical_instance_uid(str(item.instance_uid or '')) == instance_uid]
    if len(matches) != 1:
        raise ScenarioRulesError("scenario_context_instance_not_current")
    install = matches[0]
    root = str(getattr(install, "root", "") or "")
    from mcd_agent.mautic_local_context import cached_local_context
    local = None
    layout_fields = {"project_root", "mautic_application_root", "console_relative_path", "table_prefix"}
    if required & layout_fields:
        try:
            local = cached_local_context(install)
        except ValueError as exc:
            raise ScenarioRulesError(str(exc)) from exc
    source_version = str(read_cached_mautic_version(root) or (getattr(install, "mautic_context", None) or {}).get("source_version") or "").strip()
    if not source_version and "source_version" in required:
        raise ScenarioRulesError("scenario_context_version_unavailable")
    raw_php_bin = getattr(install, "runtime_php_bin", "") or getattr(config, "php_bin", "") or "php"
    # Do not make an unrelated scenario depend on an unused runtime field;
    # normalize only when the selected rules actually bind php_bin.
    php_bin = _normalize_runtime_executable(raw_php_bin) if "php_bin" in required else str(raw_php_bin)
    run_as_user = str(getattr(install, "runtime_user", "") or getattr(config, "mautic_run_as_user", "") or "www-data")
    domain = str(getattr(install, "primary_domain", "") or "").strip()
    health_url = str((getattr(install, "mautic_context", None) or {}).get("health_url") or "").strip()
    if not health_url and "health_url" in required:
        raise ScenarioRulesError("scenario_context_health_url_unavailable")
    composer_bin = str((getattr(install, "mautic_context", None) or {}).get("composer_bin") or "").strip()
    if "composer_bin" in required:
        if not composer_bin and install.install_type == "composer":
            raise ScenarioRulesError("scenario_context_composer_bin_unavailable")
        if composer_bin:
            if not Path(composer_bin).is_absolute():
                raise ScenarioRulesError("scenario_context_runtime_executable_invalid")
            composer_bin = _normalize_runtime_executable(composer_bin)
    identity = resolve_agent_identity(config) if required & {"host_name", "local_hostname"} else {}
    db = databases.get(root) or {}
    consumers_json = None
    if "database_consumers_json" in required:
        consumers = []
        unknown = 0
        for item in cached:
            other_db = databases.get(item.root) or {}
            if not all(other_db.get(field) for field in ("host", "port", "name", "user")):
                unknown += 1
                continue
            if (db.get("name") and other_db["name"] == db["name"]) or (db.get("user") and other_db["user"] == db["user"]):
                consumers.append({"root": item.root, "instance_uid": item.instance_uid,
                    "database_host": other_db["host"], "database_port": str(other_db["port"]),
                    "database_name": other_db["name"], "database_user": other_db["user"]})
        value = {"schema": "mcd-database-consumer-inventory-v1", "scope": "registered_instance_inventory",
                 "complete": unknown == 0, "unknown_count": unknown, "selected_root": root, "consumers": consumers}
        encoded = json.dumps(value, sort_keys=True, separators=(",", ":"))
        consumers_json = encoded if len(encoded) <= 4096 else None
    return {
        "instance_uid": instance_uid,
        "application_root": root,
        "project_root": local["layout"]["project_root"] if local else None,
        "mautic_application_root": local["context"]["application_root"] if local else None,
        "console_relative_path": local["layout"]["console_relative_path"] if local else None,
        "table_prefix": local["context"]["table_prefix"] if local else None,
        "source_version": source_version,
        "install_type": str(getattr(install, "install_type", "") or ""),
        "run_as_user": run_as_user,
        "php_bin": php_bin,
        "health_url": health_url,
        "composer_bin": composer_bin,
        "instance_name": str(getattr(install, "name", "") or ""),
        "primary_domain": domain or (expected_domain if include_retired else None),
        "domains_json": json.dumps(list(getattr(install, "domains", None) or ([domain or expected_domain] if domain or expected_domain else []))),
        "instance_code": getattr(install, "instance_code", None),
        "database_name": db.get("name") or None,
        "database_user": db.get("user") or None,
        "database_host": db.get("host") or None,
        "database_port": str(db["port"]) if db.get("port") else None,
        "database_consumers_json": consumers_json,
        "host_name": str(identity.get("effective_hostname") or ""),
        "local_hostname": str(identity.get("local_hostname") or ""),
    }
