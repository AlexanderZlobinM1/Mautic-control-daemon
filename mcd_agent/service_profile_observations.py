"""Bound public observations from verified external service-profile executions.

No component probes, system formulas or activation recipes live here.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from typing import Any

from mcd_agent.host_identity import resolve_agent_identity
from mcd_agent.state_db import connect_state_db

CAPABILITY = "service-profile-runtime-observations-v1"
SCHEMA = "mcd-service-profile-runtime-observation-v1"


def _json(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode()


def _host(cfg: Any) -> str:
    identity = resolve_agent_identity(cfg)
    return str(identity.get("effective_mcc_host_name") or identity.get("effective_hostname") or "")


def _artifact(fetched: dict[str, Any]) -> dict[str, str] | None:
    handler = fetched.get("external_handler")
    row = handler.get("artifact") if isinstance(handler, dict) else None
    if not isinstance(row, dict):
        return None
    selected = {key: row.get(key) for key in ("key", "sha256", "entrypoint")}
    if (any(not isinstance(value, str) or not value for value in selected.values())
            or not re.fullmatch(r"[0-9a-f]{64}", selected["sha256"])):
        return None
    return selected


def _cached_artifact(cfg: Any, artifact: dict[str, str]) -> bool:
    # Read-only verification. Missing material never triggers GET/HEAD,
    # extraction, chmod, selection updates or central membership checks.
    from mcd_agent.custom_scripts import (
        _parse_manifest, _safe_cached_bytes, _component_coordinates,
        _installed_external_component,
    )
    try:
        root = Path(cfg.custom_cache_dir)
        rows = _parse_manifest(json.loads(_safe_cached_bytes(root, "manifest.json")), deduplicate=False)
        if not any(all(row.get(key) == value for key, value in artifact.items()) for row in rows):
            return False
        component = _component_coordinates(artifact["key"])
        if component:
            installed = _installed_external_component(cfg, component[0])
            if isinstance(installed, dict) and all(installed.get(key) == value for key, value in artifact.items()):
                return True
        key, digest = artifact["key"], artifact["sha256"]
        raw = _safe_cached_bytes(root, f"downloads/{key}/{key}-{digest}.tar.gz")
        return hashlib.sha256(raw).hexdigest() == digest
    except (OSError, ValueError, RuntimeError, TypeError, KeyError):
        return False


def _read(cfg: Any, component: str, runtime_store: Any = None) -> dict[str, Any] | None:
    key = f"service_profile:{component}:runtime_observation"
    try:
        if runtime_store is not None:
            record = runtime_store.get_runtime_sync(key)
        else:
            connection = connect_state_db(Path(cfg.state_db_path).resolve().as_uri() + "?mode=ro", uri=True, read_only=True)
            try:
                row = connection.execute("SELECT payload_json FROM runtime_sync WHERE key=?", (key,)).fetchone()
                record = json.loads(row[0]) if row else None
            finally:
                connection.close()
        if (not isinstance(record, dict) or record.get("schema") != SCHEMA
                or record.get("component") != component or record.get("host") != _host(cfg)
                or not isinstance(record.get("artifact"), dict)
                or not isinstance(record.get("facts"), dict)
                or not record["facts"] or len(record["facts"]) > 64
                or any(not isinstance(key, str) or not key or len(key) > 128
                       or type(value) not in {str, int, float, bool, type(None)}
                       for key, value in record["facts"].items())
                or not isinstance(record.get("capabilities"), list)
                or len(record["capabilities"]) > 64
                or any(not isinstance(value, str) or not re.fullmatch(r"[a-z0-9][a-z0-9._:-]{0,127}", value)
                       for value in record["capabilities"])
                or len(set(record["capabilities"])) != len(record["capabilities"])
                or not isinstance(record.get("observed_at_utc"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", str(record.get("receipt_sha256") or ""))
                or set(record["artifact"]) != {"key", "sha256", "entrypoint"}
                or any(not isinstance(value, str) for value in record["artifact"].values())
                or len(_json(record)) > 32768
                or not _cached_artifact(cfg, record["artifact"])):
            return None
        return record
    except Exception:
        return None


def request_context(cfg: Any, component: str, runtime_store: Any = None) -> dict[str, Any]:
    record = _read(cfg, component, runtime_store)
    if record is None:
        return {}
    return {f"{component}_runtime_facts": record["facts"],
            "service_profile_capabilities": record["capabilities"],
            "service_profile_observation": {key: record[key] for key in
                ("schema", "component", "artifact", "observed_at_utc", "receipt_sha256")}}


def cache_result(cfg: Any, component: str, fetched: dict[str, Any], result: dict[str, Any], runtime_store: Any = None) -> bool:
    """Call only after the existing verified external terminal decoder."""
    observation = result.get("runtime_observation")
    artifact = _artifact(fetched)
    handler = fetched.get("external_handler")
    if (not isinstance(observation, dict) or observation.get("schema") != SCHEMA
            or observation.get("status") != "ok" or observation.get("component") != component
            or fetched.get("component") != component or not isinstance(handler, dict)
            or handler.get("component") != component or handler.get("state") != "active"
            or handler.get("active") is not True
            or artifact is None):
        return False
    facts, capabilities = observation.get("facts"), observation.get("capabilities")
    if (not isinstance(facts, dict) or not facts or len(facts) > 64
            or any(not isinstance(key, str) or not key or len(key) > 128
                   or type(value) not in {str, int, float, bool, type(None)} for key, value in facts.items())
            or not isinstance(capabilities, list) or len(capabilities) > 64
            or any(not isinstance(cap, str) or not re.fullmatch(r"[a-z0-9][a-z0-9._:-]{0,127}", cap) for cap in capabilities)
            or len(set(capabilities)) != len(capabilities)):
        return False
    try:
        if len(_json(observation)) > 16384:
            return False
        record = {"schema": SCHEMA, "component": component, "host": _host(cfg),
                  "facts": facts, "capabilities": capabilities, "artifact": artifact,
                  "receipt_sha256": hashlib.sha256(_json(result)).hexdigest(),
                  "observed_at_utc": datetime.now(timezone.utc).isoformat()}
        if not record["host"] or not _cached_artifact(cfg, artifact):
            return False
        owned_store = runtime_store is None
        if owned_store:
            from mcd_agent.daemon import TaskStore
            runtime_store = TaskStore(cfg.state_db_path, cfg)
        try:
            runtime_store.put_runtime_sync(f"service_profile:{component}:runtime_observation", record)
        finally:
            if owned_store:
                runtime_store.close()
        return True
    except Exception:
        return False


def automatic_write_ready(cfg: Any, component: str, fetched: dict[str, Any], runtime_store: Any = None) -> bool:
    profile = fetched.get("profile")
    handler = fetched.get("external_handler")
    modes = handler.get("supported_apply_modes") if isinstance(handler, dict) else None
    if (not isinstance(profile, dict) or profile.get("apply_mode") != "next_start"
            or profile.get("observation_only") is True or not isinstance(handler, dict)
            or handler.get("active") is not True or handler.get("state") != "active"
            or not isinstance(modes, list) or "next_start" not in modes):
        return False
    record = _read(cfg, component, runtime_store)
    return bool(record is not None and record["artifact"] == _artifact(fetched)
                and f"{component}-profile-next-start-v1" in record["capabilities"])
