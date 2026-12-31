"""MCC release selection and live admission for line-based upgrade scenarios."""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from typing import Any, Mapping
from urllib import error, request
from urllib.parse import urlsplit

from mcd_agent.mcc_transport import mcc_request
from mcd_agent.plugin_inventory import PLUGIN_INVENTORY_SCHEMA, canonical_inventory, inventory_sha256, runtime_key
from mcd_agent.scenario_rules import ScenarioRulesError
from mcd_agent.state_db import connect_state_db


READINESS_KEY = "mautic_install_readiness"
_DATABASE_KEY = "mautic_upgrade_database:"
_RELEASES_PATH = "/agent/mautic/releases"
_VERSION = re.compile(r"(0|[1-9][0-9]{0,4})\.(0|[1-9][0-9]{0,4})\.(0|[1-9][0-9]{0,4})")
_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_MAX_BLOCKERS = 20


class TransitionDenied(ScenarioRulesError):
    def __init__(self, blockers: list[str]):
        super().__init__("upgrade_transition_denied")
        self.details = {"blockers": blockers[:_MAX_BLOCKERS], "blocker_count": len(blockers)}


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _https_url(value: object) -> bool:
    if not isinstance(value, str) or re.search(r"[\s\\\x00-\x1f\x7f]", value):
        return False
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return False
    return (parsed.scheme == "https" and bool(parsed.hostname) and port != 0
            and parsed.username is None and parsed.password is None and not parsed.fragment)


def _mcc_json(config: Any, suffix: str, *, payload: dict[str, Any] | None = None,
              scenario: Mapping[str, Any] | None = None) -> dict[str, Any]:
    from mcd_agent.api import registration_for_state

    state_path = getattr(config, "state_db_path", None)
    registration = registration_for_state(state_path) if state_path else None
    if registration:
        base = registration["mcc_origin"]
        token = registration.get("catalog_credential")
        if not _https_url(base) or urlsplit(base).path or urlsplit(base).query or not token:
            raise ScenarioRulesError("upgrade_registered_catalog_unavailable")
    else:
        base = str(getattr(config, "mcc_url", "") or "").strip().rstrip("/")
        token = str(getattr(config, "mcc_token", "") or "").strip()
    if not registration and base.startswith("http://"):
        # Older installations still use a private HTTP control URL. Their
        # existing state sync separately identifies the HTTPS publication API.
        from mcd_agent.scenario_sync import published_api_origin
        base = published_api_origin(config, scenario_id=scenario["scenario_id"],
                                    revision=scenario["scenario_revision"],
                                    catalog_sha256=scenario["catalog_sha256"]) if scenario else ""
        if not base:
            raise ScenarioRulesError("upgrade_release_authority_https_required")
    if not _https_url(base) or urlsplit(base).query or not token:
        raise ScenarioRulesError("upgrade_release_authority_unavailable")
    if not base.endswith("/api/v1"):
        base += "/api/v1"
    req = mcc_request(base + _RELEASES_PATH + suffix,
                      data=json.dumps(payload, separators=(",", ":")).encode() if payload is not None else None,
                      headers={"Authorization": "Bearer " + token, "Accept": "application/json",
                               **({"Content-Type": "application/json"} if payload is not None else {})})
    try:
        with request.build_opener(_NoRedirect()).open(req, timeout=15) as response:
            raw = response.read(_MAX_RESPONSE_BYTES + 1)
    except error.HTTPError as exc:
        exc.close()
        code = ("upgrade_transition_denied" if payload is not None and exc.code in {403, 409}
                else "upgrade_release_authority_unavailable")
        raise ScenarioRulesError(code) from None
    except (OSError, ValueError):
        raise ScenarioRulesError("upgrade_release_authority_unavailable") from None
    if len(raw) > _MAX_RESPONSE_BYTES:
        raise ScenarioRulesError("upgrade_release_authority_response_invalid")
    try:
        result = json.loads(raw)
    except (ValueError, RecursionError):
        raise ScenarioRulesError("upgrade_release_authority_response_invalid") from None
    if not isinstance(result, dict):
        raise ScenarioRulesError("upgrade_release_authority_response_invalid")
    return result


def _version(value: object) -> tuple[int, ...]:
    return tuple(map(int, value.split("."))) if isinstance(value, str) and _VERSION.fullmatch(value) else ()


def uses_line_targets(manifest: Mapping[str, Any]) -> bool:
    targets = manifest.get("targets")
    return isinstance(targets, list) and any(
        isinstance(row, Mapping)
        and (
            "target_line" in row
            or (
                row.get("upgrade_kind") == "intra_line"
                and row.get("line_scope") == "same_line"
                and "source_line" not in row
                and "target_line" not in row
            )
        )
        for row in targets
    )


def transition_sources(scenarios: list[Mapping[str, Any]]) -> set[tuple[str, str]]:
    """Find source placements whose loaded definitions require DB facts."""
    for row in scenarios:
        if row.get("scenario_id") != "mautic-upgrade":
            continue
        try:
            raw = Path(row["catalog_path"]).read_bytes()
            if hashlib.sha256(raw).hexdigest() != row["catalog_sha256"]:
                return set()
            targets = json.loads(raw)["targets"]
            return {(route["source_line"], install_type) for route in targets
                    if route.get("upgrade_kind") == "release_transition"
                    for install_type in route["install_types"]}
        except (OSError, ValueError, TypeError, AttributeError, KeyError):
            return set()
    return set()


def observe_database(store: Any, install: Any) -> dict[str, Any] | None:
    """Extend normal state observation using the selected instance's DB session."""
    from mcd_agent.db import MauticDB
    from mcd_agent.install_readiness import _database_version_tuple

    db = install.db
    binding = {"root": install.root, "database_host": db.host if db else None,
               "database_name": db.name if db else None, "database_port": str(db.port) if db else None}
    facts = None
    if db is not None:
        try:
            # The numeric protocol version alone does not distinguish
            # Percona from Oracle MySQL.
            with closing(MauticDB(db)._connect(timeout_sec=5)) as connection, connection.cursor() as cursor:
                cursor.execute("SELECT VERSION() AS version, @@version_comment AS distribution")
                row = cursor.fetchone() or {}
            version = row.get("version")
            brand = f"{version} {row.get('distribution') or ''}".casefold()
            if isinstance(version, str) and re.match(r"^\d+\.\d+", version):
                engine = ("mariadb" if "mariadb" in brand else
                          "percona" if "percona" in brand else "mysql")
                facts = {"engine": engine, "version": version,
                         "version_tuple": _database_version_tuple(version, engine), "active": True}
        except Exception:
            # A failed current observation cannot authorize with older facts.
            facts = None
    key = _DATABASE_KEY + install.instance_uid
    observed = {"binding": binding, "database": facts}
    if store.get_runtime_sync(key) != observed:
        store.put_runtime_sync(key, observed)
    return facts


def transition_facts(readiness: Mapping[str, Any], php_bin: str, database: Any,
                     plugins: Any, *, uid: str, root: str) -> dict[str, Any]:
    """Project the same selected observations for MCC state and CLI admission."""
    php = readiness.get("php")
    versions = php.get("versions", {}) if isinstance(php, Mapping) else {}
    # Readiness stores the observed path; the scenario context resolves symlinks.
    php_version = ""
    if php_bin and Path(php_bin).is_absolute() and isinstance(versions, Mapping):
        executable = Path(php_bin).resolve()
        php_version = next((version for version, fact in versions.items()
                            if isinstance(fact, Mapping) and fact.get("binary")
                            and Path(fact["binary"]).resolve() == executable), "")
    plugin_observation = plugins if isinstance(plugins, Mapping) else {}
    inventory = plugin_observation.get("inventory")
    return {
        "php_version": php_version,
        "database": ({key: database[key] for key in ("engine", "version", "version_tuple", "active")
                      if key in database} if isinstance(database, Mapping) else None),
        "plugins_complete": (plugin_observation.get("schema") == PLUGIN_INVENTORY_SCHEMA
                              and plugin_observation.get("instance_uid") == uid
                              and plugin_observation.get("root") == root
                              and plugin_observation.get("status") == "ok"
                              and plugin_observation.get("complete") is True
                              and plugin_observation.get("last_known") is False
                              and isinstance(inventory, list)
                              and plugin_observation.get("inventory_sha256") == inventory_sha256(inventory)),
    }


def _zip_fields(artifact: Any) -> dict[str, str]:
    if not isinstance(artifact, Mapping):
        raise ScenarioRulesError("upgrade_release_zip_artifact_unavailable")
    url, digest, size = (artifact.get(key) for key in ("url", "sha256", "size"))
    if (not _https_url(url) or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)
            or type(size) is not int or not 0 < size <= 1024 * 1024 * 1024):
        raise ScenarioRulesError("upgrade_release_zip_artifact_unavailable")
    return {"upgrade_zip_url": url, "upgrade_zip_sha256": digest, "upgrade_zip_size": str(size)}


def _resolve_same_line(config: Any, line: str, source: tuple[int, ...], requested: str,
                       *, resume: bool, scenario: Mapping[str, Any] | None) -> tuple[str | None, Mapping[str, Any]]:
    releases = _mcc_json(config, "", scenario=scenario)
    branches = releases.get("branches")
    if releases.get("status") != "ok" or not isinstance(branches, Mapping):
        raise ScenarioRulesError("upgrade_release_authority_response_invalid")
    branch = branches.get(line, {})
    approved = branch.get("version") if isinstance(branch, Mapping) else None
    if not approved:
        return None, releases
    parsed = _version(approved)
    if parsed[:2] != source[:2]:
        raise ScenarioRulesError("upgrade_release_authority_response_invalid")
    if parsed < source or parsed == source and not resume or requested and approved != requested:
        return None, releases
    return approved, releases


def select_target(config: Any, manifest: Mapping[str, Any], providers: Mapping[str, Any],
                  requested: str, resume: Mapping[str, Any], *,
                  scenario: Mapping[str, Any] | None = None) -> tuple[str | None, dict[str, str]]:
    """Resolve the route without granting permission to run a transition."""
    source = _version(providers["source_version"])
    target = _version(requested) if requested else source
    if not source:
        raise ScenarioRulesError("scenario_rules_source_version_invalid")
    if not target or requested and (target < source or target == source and not resume):
        return None, {}
    source_line = ".".join(map(str, source[:2]))
    target_line = ".".join(map(str, target[:2]))
    cross_line = source_line != target_line
    original = _version(resume.get("resume_source_version"))
    if resume and original[:2] != source[:2]:
        raise ScenarioRulesError("upgrade_transition_resume_unsupported")
    kind = "release_transition" if cross_line else "intra_line"
    install_type = providers["install_type"]
    exact_routes = [row for row in manifest["targets"]
                    if isinstance(row, Mapping) and row.get("upgrade_kind") == kind
                    and row.get("source_line") == source_line and row.get("target_line") == target_line
                    and isinstance(row.get("install_types"), list) and install_type in row["install_types"]]
    # A neutral same-line route is an explicit catalog capability, never an
    # implicit fallback for a malformed or incomplete route.  Exact legacy
    # routes win so old closures retain their original selection semantics.
    routes = exact_routes
    if not routes and kind == "intra_line":
        routes = [row for row in manifest["targets"]
                  if isinstance(row, Mapping) and row.get("upgrade_kind") == "intra_line"
                  and row.get("line_scope") == "same_line"
                  and "source_line" not in row and "target_line" not in row
                  and isinstance(row.get("install_types"), list) and install_type in row["install_types"]]
    if len(routes) > 1:
        raise ScenarioRulesError("upgrade_release_route_ambiguous")
    if not routes:
        return None, {}
    if cross_line:
        return requested, {}

    approved, releases = _resolve_same_line(config, source_line, source, requested,
                                           resume=bool(resume), scenario=scenario)
    if not approved or install_type != "zip":
        return approved, {}
    discovered = releases.get("discovered_branches")
    branch = discovered.get(source_line) if isinstance(discovered, Mapping) else None
    versions = branch.get("versions") if isinstance(branch, Mapping) else None
    matches = ([row for row in versions if isinstance(row, Mapping) and row.get("version") == approved]
               if isinstance(versions, list) else [])
    if len(matches) != 1:
        raise ScenarioRulesError("upgrade_release_zip_artifact_unavailable")
    return approved, _zip_fields({key: matches[0].get("zip_" + key) for key in ("url", "sha256", "size")})


def _cached_transition_facts(config: Any, providers: Mapping[str, Any]) -> dict[str, Any]:
    uid = providers["instance_uid"]
    uri = Path(config.state_db_path).absolute().as_uri() + "?mode=ro"
    try:
        with closing(connect_state_db(uri, uri=True, read_only=True)) as conn:
            rows = conn.execute("SELECT key,payload_json FROM runtime_sync WHERE key IN (?,?,?)",
                                (READINESS_KEY, runtime_key(uid), _DATABASE_KEY + uid))
            cached = {key: json.loads(raw) for key, raw in rows}
    except (sqlite3.Error, ValueError):
        raise ScenarioRulesError("upgrade_transition_cached_facts_unavailable") from None

    readiness = cached.get(READINESS_KEY)
    if not isinstance(readiness, Mapping):
        raise ScenarioRulesError("upgrade_transition_cached_facts_unavailable")
    observation = cached.get(_DATABASE_KEY + uid)
    if not isinstance(observation, Mapping):
        raise ScenarioRulesError("upgrade_transition_database_facts_unavailable")
    binding = {"root": providers["application_root"], **{key: providers.get(key) for key in
               ("database_host", "database_name", "database_port")}}
    if observation.get("binding") != binding:
        raise ScenarioRulesError("upgrade_transition_database_facts_unavailable")

    plugin_observation = cached.get(runtime_key(uid))
    observed = transition_facts(readiness, providers.get("php_bin", ""), observation.get("database"),
                                plugin_observation, uid=uid, root=providers["application_root"])
    if not observed["php_version"]:
        raise ScenarioRulesError("upgrade_transition_php_facts_unavailable")
    if not observed["database"] or not observed["database"].get("version") or not observed["database"].get("engine"):
        raise ScenarioRulesError("upgrade_transition_database_facts_unavailable")
    if not observed.pop("plugins_complete"):
        raise ScenarioRulesError("upgrade_transition_plugin_facts_unavailable")
    return {**observed, "plugins": canonical_inventory(plugin_observation["inventory"])}


def authorize_transition(config: Any, providers: Mapping[str, Any], target: str, *,
                         scenario: Mapping[str, Any] | None = None) -> dict[str, str]:
    from mcd_agent.host_identity import resolve_agent_identity

    payload = {key: providers[key] for key in ("instance_uid", "source_version", "install_type")}
    payload.update(target_version=target, **_cached_transition_facts(config, providers))
    host_name = resolve_agent_identity(config).get("effective_mcc_host_name")
    if host_name:
        payload["host_name"] = host_name
    decision = _mcc_json(config, "/transition-check", payload=payload, scenario=scenario)
    if decision.get("allowed") is False:
        blockers = decision.get("blockers")
        if (not isinstance(blockers, list) or not blockers or len(blockers) > 256
                or any(not isinstance(item, str) or not 1 <= len(item) <= 256
                       or not item.isprintable() for item in blockers)):
            raise ScenarioRulesError("upgrade_transition_decision_invalid")
        raise TransitionDenied(blockers)
    revision = decision.get("policy_revision")
    if (decision.get("allowed") is not True or decision.get("blockers") != []
            or type(revision) is not int or revision < 0):
        raise ScenarioRulesError("upgrade_transition_decision_invalid")
    return {"upgrade_transition_policy_revision": str(revision),
            **(_zip_fields(decision.get("zip_artifact")) if providers["install_type"] == "zip" else {})}


def require_source_migration_history(config: Any, providers: Mapping[str, Any]) -> None:
    """Refuse a transition before Composer if the source ledger is unknown."""
    from mcd_agent.db import MauticDB
    from mcd_agent.mautic_local_context import load_cached_install
    from mcd_agent.mautic_patch_facts import PatchFactsError, ReadOnlyObserver

    try:
        install = load_cached_install(config, instance_uid=providers["instance_uid"])
        db = install.db
        if (db is None or install.root != providers["application_root"]
                or db.host != providers["database_host"] or str(db.port) != providers["database_port"]
                or db.name != providers["database_name"] or db.table_prefix != providers["table_prefix"]):
            raise ScenarioRulesError("upgrade_source_migration_database_binding_changed")
        with closing(MauticDB(db)._connect(timeout_sec=5)) as connection:
            ReadOnlyObserver(connection, db.table_prefix).require_migration_history()
    except PatchFactsError as exc:
        raise ScenarioRulesError("upgrade_source_migration_history_unproven") from exc
    except ScenarioRulesError:
        raise
    except Exception:
        raise ScenarioRulesError("upgrade_source_migration_database_unavailable") from None
