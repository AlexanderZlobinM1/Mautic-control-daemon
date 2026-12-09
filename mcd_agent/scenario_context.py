"""Observed instance context providers for catalog-declared scenarios."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from mcd_agent.scenario_rules import ScenarioRulesError


def provide(config: Any, instance_uid: str, *, required_fields: set[str] | None = None) -> dict[str, Any]:
    from mcd_agent.instance_uid import canonical_instance_uid
    from mcd_agent.inventory import InstanceInventory
    from mcd_agent.install_type import detect_install_type
    from mcd_agent.mautic_version_cache import read_mautic_version_evidence_read_only
    from mcd_agent.host_identity import resolve_agent_identity

    required = required_fields if required_fields is not None else {"source_version", "health_url"}
    instance_uid = canonical_instance_uid(instance_uid)

    inventory = InstanceInventory(str(config.state_db_path))
    try:
        matches = [
            item for item in inventory.list_instances()
            if canonical_instance_uid(str(getattr(item, "instance_uid", ""))) == instance_uid
        ]
    finally:
        inventory.close()
    if len(matches) != 1:
        raise ScenarioRulesError("scenario_context_instance_not_current")
    install = matches[0]
    root = str(getattr(install, "root", "") or "")
    evidence = read_mautic_version_evidence_read_only(root)
    source_version = str(evidence.get("version") or "").strip()
    if not source_version and "source_version" in required:
        raise ScenarioRulesError("scenario_context_version_unavailable")
    php_bin = str(getattr(install, "runtime_php_bin", "") or getattr(config, "php_bin", "") or "php")
    run_as_user = str(getattr(install, "runtime_user", "") or getattr(config, "mautic_run_as_user", "") or "www-data")
    domain = str(getattr(install, "primary_domain", "") or "").strip()
    health_url = str(getattr(install, "health_url", "") or "").strip() or ("https://" + domain.rstrip("/") + "/s/login" if domain else "")
    if not health_url and "health_url" in required:
        raise ScenarioRulesError("scenario_context_health_url_unavailable")
    identity = resolve_agent_identity(config) if required & {"host_name", "local_hostname"} else {}
    return {
        "instance_uid": instance_uid,
        "application_root": root,
        "source_version": source_version,
        "install_type": str(getattr(install, "install_type", "") or (detect_install_type(root) if "install_type" in required else "")),
        "run_as_user": run_as_user,
        "php_bin": php_bin,
        "health_url": health_url,
        "composer_bin": str(getattr(install, "composer_bin", "") or getattr(config, "composer_bin", "") or ""),
        "instance_name": str(getattr(install, "name", "") or ""),
        "primary_domain": domain,
        "host_name": str(identity.get("effective_hostname") or ""),
        "local_hostname": str(identity.get("local_hostname") or ""),
    }
