from __future__ import annotations

from contextlib import contextmanager, nullcontext
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace

import pytest

from mcd_agent import mautic_upgrade_release as release, scenario_command_runtime as runtime
from mcd_agent.plugin_inventory import observation, runtime_key
from mcd_agent.scenario_rules import ScenarioRulesError


SOURCE = "7.1.13"
TARGET = "7.2.19"
UID = "fixture"


def _route(source, target, kind, *types):
    return {"source_line": source, "target_line": target, "upgrade_kind": kind, "install_types": list(types)}


@pytest.fixture
def routes():
    return {"targets": [_route("7.2", "7.2", "intra_line", "composer", "zip"),
                        _route("7.1", "7.2", "release_transition", "composer")]}


def test_same_line_uses_only_the_approved_forward_target(routes, monkeypatch):
    def fetch(_config, suffix, *, scenario):
        assert suffix == ""
        return {"status": "ok", "branches": {"7.2": {"version": TARGET}, "7.3": {"version": "7.3.22"}}}

    monkeypatch.setattr(release, "_mcc_json", fetch)
    instance = {"source_version": "7.2.5", "install_type": "composer"}
    assert release.select_target(None, routes, instance, "", {}) == (TARGET, {})
    assert release.select_target(None, routes, instance, TARGET, {}) == (TARGET, {})
    for unsupported in ("7.2.9", "7.2.5", "7.2.1", "7.3.22"):
        assert release.select_target(None, routes, instance, unsupported, {}) == (None, {})


def test_transition_requires_explicit_target_and_matching_route(routes, monkeypatch):
    monkeypatch.setattr(release, "_mcc_json", lambda *a, **k: pytest.fail("route selection called MCC"))
    instance = {"source_version": SOURCE, "install_type": "composer"}
    assert release.select_target(None, routes, instance, "", {}) == (None, {})
    assert release.select_target(None, routes, instance, TARGET, {}) == (TARGET, {})
    instance["install_type"] = "zip"
    assert release.select_target(None, routes, instance, TARGET, {}) == (None, {})


def test_neutral_same_line_route_resolves_actual_line_after_exact_routes(monkeypatch):
    manifest = {"targets": [{"upgrade_kind": "intra_line", "line_scope": "same_line",
                             "install_types": ["composer"]}]}
    monkeypatch.setattr(release, "_mcc_json", lambda *a, **k: {
        "status": "ok", "branches": {"7.2": {"version": TARGET}},
    })
    instance = {"source_version": "7.2.5", "install_type": "composer"}
    assert release.select_target(None, manifest, instance, "", {}) == (TARGET, {})


def test_exact_same_line_route_wins_over_neutral_route(monkeypatch):
    manifest = {"targets": [
        {"source_line": "7.2", "target_line": "7.2", "upgrade_kind": "intra_line",
         "install_types": ["composer"]},
        {"upgrade_kind": "intra_line", "line_scope": "same_line", "install_types": ["composer"]},
    ]}
    monkeypatch.setattr(release, "_mcc_json", lambda *a, **k: {
        "status": "ok", "branches": {"7.2": {"version": TARGET}},
    })
    instance = {"source_version": "7.2.5", "install_type": "composer"}
    assert release.select_target(None, manifest, instance, "", {}) == (TARGET, {})


def test_uses_line_targets_accepts_neutral_same_line_manifest():
    assert release.uses_line_targets({"targets": [{
        "upgrade_kind": "intra_line", "line_scope": "same_line", "install_types": ["composer"],
    }]}) is True


def test_neutral_same_line_route_uses_normal_release_execution_path(monkeypatch):
    manifest = {"targets": [{
        "upgrade_kind": "intra_line", "line_scope": "same_line", "install_types": ["composer"],
    }]}
    monkeypatch.setattr(release, "_mcc_json", lambda *a, **k: {
        "status": "ok", "branches": {"7.2": {"version": TARGET}},
    })
    providers = {"install_type": "composer", "source_version": "7.2.3"}
    # This is the same dispatch predicate used by the normal executor before
    # selecting a target; neutral manifests must not fall into the legacy
    # target_version resolver.
    assert release.uses_line_targets(manifest)
    assert release.select_target(None, manifest, providers, "", {}) == (TARGET, {})


def test_zip_must_pin_url_sha_and_size_to_the_exact_version(routes, monkeypatch):
    row = {"version": TARGET, "zip_url": "https://artifacts.example.test/upgrade.zip",
           "zip_sha256": "a" * 64, "zip_size": 413}
    monkeypatch.setattr(release, "_mcc_json", lambda *a, **k: {
        "status": "ok", "branches": {"7.2": {"version": TARGET}},
        "discovered_branches": {"7.2": {"versions": [{"version": "7.2.20"}, row]}}})
    instance = {"source_version": "7.2.5", "install_type": "zip"}
    assert release.select_target(None, routes, instance, "", {}) == (
        TARGET, {"upgrade_zip_url": row["zip_url"], "upgrade_zip_sha256": "a" * 64, "upgrade_zip_size": "413"})
    for bad in ({"zip_size": None}, {"zip_sha256": "incomplete"}, {"zip_url": "http://example.test/upgrade.zip"}):
        with monkeypatch.context() as patch:
            for key, value in bad.items():
                patch.setitem(row, key, value)
            with pytest.raises(ScenarioRulesError, match="zip_artifact_unavailable"):
                release.select_target(None, routes, instance, "", {})


def _seed_fact_cache(tmp_path):
    config = SimpleNamespace(state_db_path=str(tmp_path / "state.db"),
                             mcc_url="https://authority.example.test/api/v1", mcc_token="fixture-token")
    php = tmp_path / "php"
    php.touch()
    alias = tmp_path / "php-alias"
    alias.symlink_to(php)
    instance = {"source_version": SOURCE, "install_type": "composer", "instance_uid": UID,
                "application_root": str(tmp_path), "php_bin": str(php),
                "database_host": "db.example.test", "database_port": "3307", "database_name": "mautic"}
    facts = {"php": {"versions": {"8.4": {"binary": str(alias)}}}}
    database = {"binding": {"root": str(tmp_path), "database_host": "db.example.test",
                            "database_port": "3307", "database_name": "mautic"},
                "database": {"engine": "mariadb", "version": "11.4.5-MariaDB",
                             "version_tuple": [11, 4, 5], "active": True}}
    plugins = observation(instance_uid=UID, root=str(tmp_path), inventory=[])
    conn = sqlite3.connect(config.state_db_path)
    try:
        with conn:
            conn.execute("CREATE TABLE runtime_sync(key TEXT PRIMARY KEY, payload_json TEXT, updated_at REAL)")
            conn.executemany("INSERT INTO runtime_sync VALUES(?,?,0)",
                             [(release.READINESS_KEY, json.dumps(facts)), (runtime_key(UID), json.dumps(plugins)),
                              (release._DATABASE_KEY + UID, json.dumps(database))])
    finally:
        conn.close()
    return config, instance


def test_common_gate_post_uses_selected_cached_facts_over_normal_mcc_transport(tmp_path, monkeypatch):
    config, instance = _seed_fact_cache(tmp_path)
    monkeypatch.setattr("mcd_agent.host_identity.resolve_agent_identity",
                        lambda _config: {"effective_mcc_host_name": "fixture-host"})

    class Opener:
        def open(self, req, *, timeout):
            assert req.full_url == config.mcc_url + "/agent/mautic/releases/transition-check"
            assert req.get_method() == "POST"
            assert req.get_header("Authorization") == "Bearer fixture-token"
            assert timeout == 15
            assert json.loads(req.data) == {
                "instance_uid": UID, "source_version": SOURCE, "target_version": TARGET,
                "install_type": "composer", "host_name": "fixture-host", "php_version": "8.4", "plugins": [],
                "database": {"engine": "mariadb", "version": "11.4.5-MariaDB",
                             "version_tuple": [11, 4, 5], "active": True},
            }
            return io.BytesIO(b'{"allowed":true,"blockers":[],"policy_revision":27}')

    def build_opener(redirect_handler):
        assert redirect_handler.redirect_request(None, None, 302, "", {}, "https://elsewhere.test/") is None
        return Opener()

    monkeypatch.setattr(release.request, "build_opener", build_opener)
    assert release.authorize_transition(config, instance, TARGET) == {"upgrade_transition_policy_revision": "27"}
    config.mcc_url = "http://authority.example.test"
    with pytest.raises(ScenarioRulesError, match="authority_https_required"):
        release.authorize_transition(config, instance, TARGET)


def test_unknown_selected_facts_fail_closed_without_network(tmp_path, monkeypatch):
    config, instance = _seed_fact_cache(tmp_path)
    monkeypatch.setattr(release, "_mcc_json", lambda *a, **k: pytest.fail("incomplete facts sent to MCC"))
    with pytest.raises(ScenarioRulesError, match="plugin_facts_unavailable"):
        with sqlite3.connect(config.state_db_path) as conn:
            conn.execute("DELETE FROM runtime_sync WHERE key=?", (runtime_key(UID),))
        release.authorize_transition(config, instance, TARGET)
    with pytest.raises(ScenarioRulesError, match="database_facts_unavailable"):
        release.authorize_transition(config, {**instance, "database_host": "external.test"}, TARGET)


def _database_connection(version, distribution, *, close=lambda: None):
    def execute(query):
        assert query == "SELECT VERSION() AS version, @@version_comment AS distribution"
    cursor = SimpleNamespace(execute=execute, fetchone=lambda: {"version": version, "distribution": distribution})
    return SimpleNamespace(cursor=lambda: nullcontext(cursor), close=close)


@pytest.mark.parametrize("version,distribution,engine,version_tuple", [
    ("5.5.5-11.4.5-MariaDB", "Debian 12", "mariadb", [11, 4, 5]),
    ("8.0.29-21.2", "Percona Server (GPL), Release 21.2", "percona", [8, 0, 29]),
    ("8.4.11", "MySQL Community Server - GPL", "mysql", [8, 4, 11]),
])
def test_normal_observation_uses_selected_database_distribution(monkeypatch, version, distribution, engine, version_tuple):
    observed = {}
    store = SimpleNamespace(get_runtime_sync=observed.get, put_runtime_sync=observed.__setitem__)
    database = SimpleNamespace(host="sql.example.test", port=3307, name="selected")
    install = SimpleNamespace(root="/srv/current", db=database, instance_uid=UID)
    closed = []
    connection = _database_connection(version, distribution, close=lambda: closed.append(True))

    def connect(client, *, timeout_sec):
        assert client.cfg is database and timeout_sec == 5
        return connection

    monkeypatch.setattr("mcd_agent.db.MauticDB._connect", connect)
    release.observe_database(store, install)
    key = release._DATABASE_KEY + UID
    assert closed == [True]
    assert observed[key]["binding"] == {"root": "/srv/current", "database_host": "sql.example.test",
                                         "database_port": "3307", "database_name": "selected"}
    assert observed[key]["database"]["engine"] == engine
    assert observed[key]["database"]["version_tuple"] == version_tuple
    monkeypatch.setattr("mcd_agent.db.MauticDB._connect", lambda _, **kw: None)
    release.observe_database(store, install)
    assert observed[key]["database"] is None


def test_normal_state_reports_same_selected_facts_as_cli(tmp_path, monkeypatch, routes):
    from test_contact_field_metadata_state import pusher_fixture
    from mcd_agent import state_push
    from mcd_agent.daemon import TaskStore
    from mcd_agent.models import DBConfig, MauticInstall

    with tempfile.TemporaryDirectory(dir=tmp_path) as root:
        store = TaskStore(str(tmp_path / "state.db"))
        try:
            pusher = pusher_fixture(tmp_path, monkeypatch, store)
            catalog = tmp_path / "catalog.json"
            catalog.write_text(json.dumps(routes))
            record = {"scenario_id": "mautic-upgrade", "catalog_path": catalog,
                      "catalog_sha256": hashlib.sha256(catalog.read_bytes()).hexdigest()}
            monkeypatch.setattr("mcd_agent.operation_support_providers.scenario_operations", lambda _: [record])
            monkeypatch.setattr(state_push, "collect_operation_support", lambda *a, **k: {})
            monkeypatch.setattr(state_push, "collect_mautic_version", lambda *a, **k: SOURCE)
            monkeypatch.setattr("mcd_agent.mautic_patch_public_catalog.fetch_catalog", lambda _: {"schema": "unavailable"})
            php_bin = str(Path(root) / "php8.4")
            monkeypatch.setattr(state_push, "collect_mautic_install_readiness", lambda _: {
                "php": {"versions": {"8.4": {"binary": php_bin}}}})
            db = DBConfig("sql.example.test", 3307, "selected", "user", "private-password", "")
            install = MauticInstall(UID, UID, root, "/console", install_type="composer",
                                    runtime_php_bin=php_bin, db=db)
            plugins = observation(instance_uid=UID, root=root, inventory=[])
            monkeypatch.setattr(state_push, "_plugin_inventory_observation", lambda *a: plugins)
            store.put_runtime_sync(runtime_key(UID), plugins)
            monkeypatch.setattr("mcd_agent.db.MauticDB._connect",
                                lambda _, **kw: _database_connection("8.4.11", "MySQL Community Server - GPL"))
            report, = pusher.build_payload(installs=[install], profile_name="fixture", now_ts=100,
                                           include_signals=False)["instances"]
            facts = report["mautic_transition_facts"]
            cached = release._cached_transition_facts(pusher.cfg, {
                "instance_uid": UID, "application_root": root, "php_bin": php_bin,
                "database_host": db.host, "database_port": str(db.port), "database_name": db.name})
            assert facts == {"php_version": cached["php_version"], "database": cached["database"],
                             "plugins_complete": True}
            assert "sql.example.test" not in json.dumps(facts) and "private-password" not in json.dumps(facts)
        finally:
            store.close()


def test_legacy_http_control_uses_only_exact_synced_https_closure_origin(tmp_path, monkeypatch):
    from mcd_agent import scenario_sync

    config = SimpleNamespace(mcd_install_dir=str(tmp_path), mcc_url="http://control.example.test",
                             mcc_token="fixture-token")
    root = scenario_sync.runtime_root(config)
    root.mkdir(parents=True)
    package_url = "/api/v1/agent/scenarios/debian/mautic-upgrade/1.0.12/"
    row = {"id": "mautic-upgrade", "version": "1.0.12", "entrypoint": "scenario.sh",
           "dependencies": [], "execution_contract": "standalone-cli-v1",
           "package": {"file": "scenario.sh", "sha256": "a" * 64, "size": 1},
           "scenario_catalog": "https://publication.example.test" + package_url + "catalog/standalone-manifest.json",
           "scenario_catalog_integrity": {"sha256": "sha256:" + "c" * 64, "size": 1}}
    manifest = scenario_sync._manifest_projection(family="debian", rows=[row])
    digest = hashlib.sha256(scenario_sync._canonical(manifest)).hexdigest()
    (root / "manifest.json").write_text(json.dumps({**manifest, "manifest_sha256": "sha256:" + digest}))
    scenario = {"scenario_id": row["id"], "scenario_revision": row["version"], "catalog_sha256": "c" * 64}

    class Opener:
        def open(self, req, *, timeout):
            assert req.full_url == "https://publication.example.test/api/v1/agent/mautic/releases"
            assert req.get_header("Authorization") == "Bearer fixture-token"
            return io.BytesIO(b'{"status":"ok","branches":{}}')

    monkeypatch.setattr(release.request, "build_opener", lambda *_: Opener())
    assert release._mcc_json(config, "", scenario=scenario)["status"] == "ok"
    with pytest.raises(ScenarioRulesError, match="authority_https_required"):
        release._mcc_json(config, "", scenario={**scenario, "catalog_sha256": "b" * 64})


@pytest.mark.parametrize("authorized,active,history", [
    (True, True, True), (False, True, True), (True, False, True), (True, True, False),
])
def test_transition_gate_precedes_intent_binding_maintenance_and_launch(tmp_path, monkeypatch, routes, authorized, active, history):
    config, instance = _seed_fact_cache(tmp_path)
    catalog = tmp_path / "manifest.json"
    catalog.write_text(json.dumps(routes))
    rules = {"module": {"id": "mautic-upgrade"}, "context": {"bindings": {
        "source_version": "selected_instance.source_version", "target": "target_resolver.latest_compatible_target"}}}
    record = {"catalog_path": catalog, "catalog_sha256": hashlib.sha256(catalog.read_bytes()).hexdigest(),
              "rules": rules, "scenario_id": "mautic-upgrade", "scenario_revision": "fixture",
              "rules_sha256": "a" * 64, "bundle_manifest_sha256": "b" * 64}
    monkeypatch.setattr(runtime, "provide", lambda *a, **k: instance.copy())
    monkeypatch.setattr(runtime, "load_local_command_rules", lambda *_: [record] if active else [])
    monkeypatch.setattr("mcd_agent.host_identity.resolve_agent_identity", lambda *_: {})
    order = []

    def materialize(_record):
        order.append("closure")
        stage = tempfile.TemporaryDirectory(dir=tmp_path)
        return stage, {}, Path(stage.name) / "scenario", None, None, None

    def decision(_config, suffix, *, payload, scenario):
        assert suffix == "/transition-check"
        assert payload["source_version"] == SOURCE and payload["target_version"] == TARGET
        order.append("gate")
        return {"allowed": authorized, "blockers": [] if authorized else ["disabled"], "policy_revision": 9}

    @contextmanager
    def admission(*_args):
        order.append("maintenance")
        yield {"admission_restored": True}

    def require_history(_config, _providers):
        order.append("source history")
        if not history:
            raise ScenarioRulesError("upgrade_source_migration_history_unproven")

    def launch(**kwargs):
        order.append("launch")
        assert kwargs["providers"]["runtime"]["upgrade_transition_policy_revision"] == "9"
        assert kwargs["providers"]["target_resolver"]["latest_compatible_target"] == TARGET
        return {"status": "succeeded", "terminal_receipt": {"status": "succeeded"}}

    monkeypatch.setattr(runtime, "_materialize", materialize)
    monkeypatch.setattr(release, "_mcc_json", decision)
    monkeypatch.setattr(release, "require_source_migration_history", require_history)
    monkeypatch.setattr(runtime, "_bind_upgrade_context", lambda *a, **k: order.append("bind"))
    monkeypatch.setattr("mcd_agent.mautic_upgrade_runtime.admission", admission)
    monkeypatch.setattr(runtime, "launch", launch)
    result = runtime._execute_record(record, {"instance_uid": UID, "run_id": "run", "target": TARGET}, {}, config)
    if not active:
        assert result["reason"] == "upgrade_transition_scenario_not_active"
        assert order == ["closure"]
    elif not authorized:
        assert result["reason"] == "upgrade_transition_denied"
        assert result["upgrade_transition"] == {"blockers": ["disabled"], "blocker_count": 1}
        assert order == ["closure", "gate"]
    elif not history:
        assert result["reason"] == "upgrade_source_migration_history_unproven"
        assert order == ["closure", "gate", "source history"]
    else:
        assert result["status"] == "succeeded"
        assert order == ["closure", "gate", "source history", "bind", "maintenance", "launch"]


@pytest.mark.parametrize("columns,recorded", [(True, True), (False, False), (True, False)])
def test_cross_line_source_migration_storage_checks_selected_db_read_only(monkeypatch, columns, recorded):
    endpoint = SimpleNamespace(host="db.example.test", port=3307, name="mautic", table_prefix="tenant_")
    root = "/exact-project"
    instance = SimpleNamespace(root=root, db=endpoint)
    queries = []

    def execute(query, parameters=()):
        queries.append((query, parameters))

    cursor = SimpleNamespace(
        execute=execute,
        fetchall=lambda: [{"data_type": "varchar", "charset": "utf8mb4", "engine": "InnoDB"}] if columns else [],
        fetchone=lambda: {"recorded": 1} if recorded else None,
    )
    connection = SimpleNamespace(cursor=lambda: nullcontext(cursor),
                                 rollback=lambda: queries.append(("rollback", ())),
                                 close=lambda: queries.append(("closed", ())))
    monkeypatch.setattr("mcd_agent.mautic_local_context.load_cached_install", lambda *_a, **_kw: instance)
    monkeypatch.setattr("mcd_agent.db.MauticDB._connect", lambda db, **_: connection if db.cfg is endpoint else None)
    providers = {"instance_uid": UID, "application_root": root, "database_host": endpoint.host,
                 "database_port": str(endpoint.port), "database_name": endpoint.name,
                 "table_prefix": endpoint.table_prefix}
    if recorded:
        release.require_source_migration_history(None, providers)
    else:
        with pytest.raises(ScenarioRulesError, match="upgrade_source_migration_history_unproven"):
            release.require_source_migration_history(None, providers)
    assert queries[0] == ("START TRANSACTION READ ONLY", ())
    assert queries[1][1] == ("tenant_migrations", "version")
    assert ("SELECT 1 AS recorded FROM `tenant_migrations` WHERE `version` <> '' LIMIT 1", ()) in queries if columns else len(queries) == 4
    assert queries[-2:] == [("rollback", ()), ("closed", ())]
