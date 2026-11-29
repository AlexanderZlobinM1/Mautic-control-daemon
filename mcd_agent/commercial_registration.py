"""Import an already-issued Portal activation into the local MCD state.

The Portal bootstrap is the authority for issuing the credential.  This
module only validates and atomically materializes that existing delivery; it
does not redeem activation codes, register installations, create jobs, or
open a network connection.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from typing import Any, Mapping
from urllib.parse import urlparse

from mcd_agent import __version__
from mcd_agent.portal_identity import dns_identity, identity_coordinate
from mcd_agent.commercial_portal import (
    CommercialState,
    _b64,
    _host_fingerprint,
    _public_commercial_key_metadata,
    canonical_json,
)
from mcd_agent.state_db import connect_state_db


SCHEMA = "mcd-portal-activation-material-v1"
CONTRACT_VERSION = "1.0"
_ACCEPTED_SCHEMAS = frozenset({SCHEMA, "portal-mcd-registration-delivery-v1", "sales-snap-registration-v1", "mcd-portal-enrollment-material-v1"})


class RegistrationMaterialError(ValueError):
    """Secret-free validation error for the bootstrap receipt."""


def _error(code: str) -> RegistrationMaterialError:
    return RegistrationMaterialError(str(code))


def _text(value: object) -> str:
    return str(value or "").strip()


def _unwrap(raw: Mapping[str, Any]) -> dict[str, Any]:
    schema = _text(raw.get("schema"))
    if schema not in _ACCEPTED_SCHEMAS:
        raise _error("portal_registration_schema_invalid")
    contract = raw.get("contract_version", CONTRACT_VERSION)
    if _text(contract) != CONTRACT_VERSION:
        raise _error("portal_registration_contract_invalid")
    for key in ("registration", "activation_material", "delivery"):
        nested = raw.get(key)
        if isinstance(nested, Mapping):
            merged = dict(nested)
            merged.setdefault("schema", schema)
            merged.setdefault("contract_version", CONTRACT_VERSION)
            return merged
    return dict(raw)


def _first(source: Mapping[str, Any], *keys: str) -> object:
    for key in keys:
        if key in source and source.get(key) not in (None, ""):
            return source.get(key)
    return None


def _portal_api_base(source: Mapping[str, Any]) -> str:
    value = _first(source, "portal_api_base", "api_base", "base_url")
    portal = source.get("portal")
    if value in (None, "") and isinstance(portal, Mapping):
        value = _first(portal, "portal_api_base", "api_base", "base_url")
    base = _text(value).rstrip("/")
    if not base.startswith("https://"):
        raise _error("portal_registration_https_required")
    parsed = urlparse(base)
    if not parsed.hostname:
        raise _error("portal_registration_url_invalid")
    if not parsed.path.rstrip("/").endswith("/api/v1/commercial"):
        base += "/api/v1/commercial"
    return base


def _commercial_key(source: Mapping[str, Any]) -> tuple[str, str, dict[str, Any]]:
    raw = source.get("commercial_key") or source.get("commercial_key_material")
    if isinstance(raw, Mapping):
        key_id = _text(_first(raw, "commercial_key_id", "key_id", "id"))
        secret = _text(_first(raw, "credential", "secret", "value", "key"))
        public = _public_commercial_key_metadata(raw)
        return key_id, secret, public
    if raw not in (None, ""):
        return _text(_first(source, "commercial_key_id")), _text(raw), {}
    return _text(_first(source, "commercial_key_id")), "", {}


def _installation_ids(source: Mapping[str, Any]) -> dict[str, str]:
    raw = _first(source, "installation_ids")
    if isinstance(raw, Mapping):
        result = {_text(key): _text(value) for key, value in raw.items() if _text(key) and _text(value)}
    elif isinstance(raw, list):
        result = {}
        for item in raw:
            if not isinstance(item, Mapping):
                raise _error("portal_registration_installations_invalid")
            identity = _text(_first(item, "local_identity", "identity"))
            installation = _text(_first(item, "installation_id", "id"))
            if not identity or not installation:
                raise _error("portal_registration_installations_invalid")
            result[identity] = installation
    else:
        installation = _text(_first(source, "installation_id"))
        identity = _text(_first(source, "local_identity", "identity"))
        result = {identity or "default": installation} if installation else {}
    if not result:
        raise _error("portal_registration_installations_invalid")
    return result


def _atomic_put(state: CommercialState, values: Mapping[str, Any]) -> None:
    with connect_state_db(state.path, timeout=30) as db:
        db.execute("BEGIN IMMEDIATE")
        for key, value in values.items():
            db.execute(
                "INSERT INTO commercial_meta(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(key), json.dumps(value, ensure_ascii=True, sort_keys=True)),
            )


def import_activation_material(
    state: CommercialState,
    material: Mapping[str, Any],
) -> dict[str, Any]:
    """Atomically install existing activation material without network I/O."""
    source = _unwrap(material)
    if source.get("schema") == "mcd-portal-enrollment-material-v1":
        return _import_dns_enrollment(state, source)
    api_base = _portal_api_base(source)
    commercial_key_id_from_material, commercial_key_secret, commercial_key_metadata = _commercial_key(source)
    credential = _text(_first(source, "portal_agent_credential", "agent_credential", "credential")) or commercial_key_secret
    agent_id = _text(_first(source, "agent_id"))
    commercial_key_id = _text(_first(source, "commercial_key_id")) or commercial_key_id_from_material
    if not credential or not agent_id or not commercial_key_id:
        raise _error("portal_registration_binding_incomplete")
    expected_fingerprint = _host_fingerprint()
    supplied_fingerprint = _text(_first(source, "host_fingerprint"))
    if supplied_fingerprint and supplied_fingerprint != expected_fingerprint:
        raise _error("portal_registration_host_mismatch")
    incoming_installations = _installation_ids(source)
    existing_agent = _text(state.get("agent_id"))
    if existing_agent and existing_agent != agent_id:
        raise _error("portal_registration_agent_mismatch")
    existing_installations = state.get("installation_ids")
    merged_installations = dict(existing_installations) if isinstance(existing_installations, Mapping) else {}
    for identity, installation in incoming_installations.items():
        old = _text(merged_installations.get(identity))
        if old and old != installation:
            raise _error("portal_registration_installation_mismatch")
        merged_installations[identity] = installation

    digest_payload = {
        "schema": SCHEMA,
        "contract_version": CONTRACT_VERSION,
        "portal_api_base": api_base,
        "agent_id": agent_id,
        "host_fingerprint": expected_fingerprint,
        "commercial_key_id": commercial_key_id,
        "installation_ids": merged_installations,
    }
    material_digest = hashlib.sha256(canonical_json(digest_payload)).hexdigest()
    previous_digest = _text(state.get("portal_registration_material_digest"))
    updates: dict[str, Any] = {
        "portal_api_base": api_base,
        "portal_agent_credential": credential,
        "agent_id": agent_id,
        "host_fingerprint": expected_fingerprint,
        "commercial_key_id": commercial_key_id,
        "installation_ids": merged_installations,
        "agent_version": _text(_first(source, "agent_version")) or __version__,
        "portal_registration_material_schema": SCHEMA,
        "portal_registration_material_digest": material_digest,
    }
    supplied_key_metadata = source.get("commercial_key_metadata")
    if isinstance(supplied_key_metadata, Mapping):
        commercial_key_metadata = {
            **commercial_key_metadata,
            **_public_commercial_key_metadata(supplied_key_metadata),
        }
    if commercial_key_metadata:
        updates["commercial_key_metadata"] = commercial_key_metadata
    for key in ("portal_registration_id",):
        value = source.get(key)
        if value is not None:
            updates[key] = value
    if state.get("commercial_portal_connection_state") in (None, ""):
        updates["commercial_portal_connection_state"] = "passive"
    _atomic_put(state, updates)
    state.delete("agent_private_key")
    state.delete("agent_key_id")
    state.delete("portal_job_signing_keys")
    return {
        "schema": "mcd-portal-registration-receipt-v1",
        "contract_version": CONTRACT_VERSION,
        "status": "configured",
        "idempotent": previous_digest == material_digest,
        "agent_id": agent_id,
        "installation_ids": merged_installations,
        "commercial_key_id": commercial_key_id,
        "host_fingerprint": expected_fingerprint,
        "material_digest": material_digest,
    }


def _import_dns_enrollment(state: CommercialState, source: Mapping[str, Any]) -> dict[str, Any]:
    if any(key in source for key in ("host_fingerprint", "public_key", "agent_private_key", "agent_key_id", "portal_job_signing_keys", "portal_artifact_signing_keys", "activation_code", "signature")):
        raise _error("portal_registration_dns_security_extension_forbidden")
    coordinate = identity_coordinate(source)
    if coordinate.get("identity_kind") != "dns":
        raise _error("portal_registration_dns_required")
    base = _portal_api_base(source)
    names = ("account_id", "agent_id", "commercial_key_id", "portal_agent_credential")
    values = {key: _text(source.get(key)) for key in names}
    if not all(values.values()):
        raise _error("portal_registration_binding_incomplete")
    installations = _installation_ids(source)
    managed = source.get("ownership") == "sales_snap_managed"
    managed_instances = source.get("managed_instances")
    if managed:
        if not installations or not isinstance(managed_instances, Mapping) or set(managed_instances) != set(installations) or len(set(installations.values())) != len(installations):
            raise _error("portal_registration_managed_binding_invalid")
        try:
            db_path = Path(state.path)
            with connect_state_db(db_path.as_uri() + "?mode=ro", uri=True, read_only=True) as db:
                registered = {uid: (root, primary, domains) for uid, root, primary, domains in db.execute("SELECT instance_uid, root, primary_domain, domains_json FROM instances")}
        except (sqlite3.Error, ValueError):
            raise _error("portal_registration_managed_inventory_required") from None
        for uid, installation_id in installations.items():
            item = managed_instances[uid]
            if not isinstance(item, Mapping):
                raise _error("portal_registration_managed_identity_invalid")
            try:
                dns = dns_identity(item.get("dns_name"))
            except ValueError:
                raise _error("portal_registration_managed_identity_invalid") from None
            local = registered.get(uid)
            try:
                domains = json.loads(local[2]) if local and local[2] else []
            except (ValueError, TypeError):
                raise _error("portal_registration_managed_inventory_mismatch") from None
            if not isinstance(domains, list) or not local or dns not in {str(value).strip().lower() for value in [local[1], *domains] if value}:
                raise _error("portal_registration_managed_inventory_mismatch")
            if not isinstance(item, Mapping) or item.get("instance_uid") != uid or item.get("installation_id") != installation_id or local[0] != item.get("root") or not Path(str(item.get("root") or "")).is_absolute() or item.get("mcc_host_name") != coordinate["local_identity"] or not _text(item.get("mcc_job_id")) or not _text(item.get("order_id")):
                raise _error("portal_registration_managed_inventory_mismatch")
            account_id = _text(item.get("account_id"))
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,191}", account_id):
                raise _error("portal_registration_managed_tenant_invalid")
    elif set(installations) != {coordinate["local_identity"]}:
        raise _error("portal_registration_installation_mismatch")
    old_agent = state.get("agent_id")
    if old_agent and state.get("identity_kind") != "dns":
        raise _error("portal_registration_legacy_binding_preserved")
    retire_unenrolled_fingerprint = False
    if state.get("host_fingerprint"):
        if managed and not old_agent and not state.get("portal_agent_credential") and not state.get("installation_ids"):
            retire_unenrolled_fingerprint = True
        else:
            raise _error("portal_registration_dns_fingerprint_forbidden")
    updates = {**values, **coordinate, "portal_api_base": base, "installation_ids": installations}
    if old_agent and managed != (state.get("ownership") == "sales_snap_managed"):
        raise _error("portal_registration_binding_mismatch")
    immutable = {key: value for key, value in updates.items() if not (managed and key == "installation_ids")}
    if old_agent and any(state.get(key) != value for key, value in immutable.items()):
        raise _error("portal_registration_binding_mismatch")
    if managed:
        updates["ownership"] = "sales_snap_managed"
        updates["managed_instances"] = dict(managed_instances)
        if "connection_state" in source:
            if source["connection_state"] != "active":
                raise _error("portal_registration_managed_connection_state_invalid")
            updates.update(commercial_portal_connection_state="active", commercial_activation_state="active", commercial_revoked=False, commercial_detached=False)
    updates["agent_version"] = __version__
    updates["portal_registration_material_schema"] = "mcd-portal-enrollment-material-v1"
    if state.get("commercial_portal_connection_state") in (None, ""):
        updates["commercial_portal_connection_state"] = "passive"
    if retire_unenrolled_fingerprint:
        state.put_many(updates, delete_keys=("host_fingerprint",))
    else:
        _atomic_put(state, updates)
    return {"schema": "mcd-portal-registration-receipt-v1", "contract_version": "1.0", "status": "configured", "idempotent": bool(old_agent), **coordinate, "account_id": values["account_id"], "agent_id": values["agent_id"], "commercial_key_id": values["commercial_key_id"], "installation_ids": installations}


def _read_material(args: argparse.Namespace) -> dict[str, Any]:
    if args.registration_file:
        raw = Path(args.registration_file).read_text(encoding="utf-8")
    elif args.registration_json:
        raw = args.registration_json
    else:
        raw = os.environ.get("SALESSNAP_REGISTRATION_JSON", "") or sys.stdin.read()
    try:
        value = json.loads(raw)
    except (TypeError, json.JSONDecodeError) as exc:
        raise _error("portal_registration_json_invalid") from exc
    if not isinstance(value, Mapping):
        raise _error("portal_registration_json_invalid")
    return dict(value)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Import existing Portal activation material into MCD")
    parser.add_argument("--state-db", required=True)
    parser.add_argument("--registration-file", default="")
    parser.add_argument("--registration-json", default="")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        receipt = import_activation_material(
            CommercialState(args.state_db),
            _read_material(args),
        )
    except RegistrationMaterialError as exc:
        receipt = {"schema": "mcd-portal-registration-receipt-v1", "contract_version": CONTRACT_VERSION, "status": "failed", "code": str(exc)}
        print(json.dumps(receipt, ensure_ascii=True, sort_keys=True))
        return 1
    print(json.dumps(receipt, ensure_ascii=True, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
