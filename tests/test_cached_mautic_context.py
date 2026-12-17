import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_mautic_patch_context import fixture
from mcd_agent.inventory import InstanceInventory
from mcd_agent.mautic_local_context import cached_local_context
from mcd_agent.mautic_patch_context import load_readonly_discovery_config
from mcd_agent.scenario_context import provide


def populated(tmp_path, monkeypatch):
    config_path, roots = fixture(tmp_path, monkeypatch, prefix="")
    for root in roots:
        (root / "app/release_metadata.json").write_text('{"version":"7.2.3"}')
    config = load_readonly_discovery_config(str(config_path))
    config.state_db_path = str(tmp_path / "state.sqlite")
    config.php_bin = "/usr/bin/php"
    config.mautic_run_as_user = "www-data"
    with InstanceInventory(config.state_db_path) as inventory:
        inventory.rescan(config)
        installs = inventory.list_instances()
    return config, installs


def test_normal_inventory_populates_context_once_commands_only_read_cache(tmp_path, monkeypatch):
    config, installs = populated(tmp_path, monkeypatch)
    selected, neighbor = installs
    before = cached_local_context(neighbor)
    # Changed source files cannot silently change the active operation context.
    (Path(selected.root) / "app/release_metadata.json").write_text('{"version":"9.9.9"}')
    def forbidden(*args, **kwargs):
        pytest.fail("command attempted fresh observation")
    monkeypatch.setattr("mcd_agent.discovery.discover_mautic", forbidden)
    monkeypatch.setattr("mcd_agent.inventory.discover_mautic", forbidden)
    monkeypatch.setattr("mcd_agent.mautic_local_context.discover_root_mapping", forbidden)
    monkeypatch.setattr("mcd_agent.mautic_version_cache.read_mautic_version_evidence_read_only", forbidden)
    monkeypatch.setattr("mcd_agent.install_type.detect_install_type", forbidden)
    result = provide(config, selected.instance_uid,
        required_fields={"source_version", "project_root", "mautic_application_root", "console_relative_path", "install_type"})
    assert result["source_version"] == "7.2.3"
    assert result["project_root"] == selected.root
    assert result["mautic_application_root"] == selected.root
    assert result["console_relative_path"] == "bin/console"
    assert result["table_prefix"] == ""
    assert result["install_type"]
    assert cached_local_context(neighbor) == before
    assert "private_secret" not in json.dumps(result)


@pytest.mark.parametrize("field,value", [("local_instance_uid", "foreign"), ("application_root", "/other"), ("table_prefix", "other_")])
def test_cache_binding_conflicts_fail_without_rediscovery(tmp_path, monkeypatch, field, value):
    _config, installs = populated(tmp_path, monkeypatch)
    selected = installs[0]
    selected.mautic_context["context"][field] = value
    with pytest.raises(ValueError, match="cached_instance_context_binding_mismatch"):
        cached_local_context(selected)


def test_missing_context_does_not_invent_layout_or_read_files(tmp_path, monkeypatch):
    config, installs = populated(tmp_path, monkeypatch)
    with InstanceInventory(config.state_db_path) as inventory:
        inventory.conn.execute("UPDATE instances SET mautic_context_json=NULL")
        inventory.conn.commit()
    with pytest.raises(ValueError, match="cached_instance_context_unavailable"):
        cached_local_context(SimpleNamespace(mautic_context=None))
    from mcd_agent.scenario_rules import ScenarioRulesError
    with pytest.raises(ScenarioRulesError, match="cached_instance_context_unavailable"):
        provide(config, installs[0].instance_uid, required_fields={"project_root"})


def test_normal_rescan_persists_install_type_without_database_context(tmp_path, monkeypatch):
    from mcd_agent.operation_support import collect_operation_support
    from test_contact_field_metadata_state import Store, pusher_fixture

    config_path, roots = fixture(tmp_path, monkeypatch)
    composer, zip_root = roots
    (composer / "composer.json").write_text('{"name":"mautic/recommended-project"}')
    for root in roots:
        (root / "app/config/local.php").write_text("<?php $parameters = [];")
        (root / "app/release_metadata.json").write_text('{"version":"7.1.3"}')
    config = load_readonly_discovery_config(str(config_path))
    config.state_db_path = str(tmp_path / "state.sqlite")
    with InstanceInventory(config.state_db_path) as inventory:
        inventory.rescan(config)
        with inventory.conn:
            inventory.conn.execute("UPDATE instances SET install_type=NULL")
        inventory.rescan(config)
        installs = inventory.list_instances()

    expected = {str(composer): "composer", str(zip_root): "zip"}
    assert {install.root: install.install_type for install in installs} == expected
    assert all(install.mautic_context is None for install in installs)
    for install in installs:
        report = collect_operation_support(config, instance_uid=install.instance_uid, scenarios=[])
        assert report["status"] == "ok"
        assert report["instance"]["install_type"] == expected[install.root]
    store = Store()
    store.list_runtime_sync = lambda prefix: [(key, value) for key, value in store.values.items() if key.startswith(prefix)]
    monkeypatch.setattr("mcd_agent.mautic_patch_public_catalog.fetch_catalog", lambda _config: {"schema": "unavailable"})
    pusher = pusher_fixture(tmp_path, monkeypatch, store)
    payload = pusher.build_payload(installs=installs, profile_name="fixture", now_ts=100, include_signals=False)
    assert {row["root"]: row["install_type"] for row in payload["instances"]} == expected

    # A PHP console and config alone do not prove this is a ZIP release.
    (zip_root / "app/release_metadata.json").unlink()
    with InstanceInventory(config.state_db_path) as inventory:
        inventory.rescan(config)
        installs = inventory.list_instances()
        unrecognized = next(install for install in installs if install.root == str(zip_root))
    assert unrecognized.install_type is None
    payload = pusher.build_payload(installs=installs, profile_name="fixture", now_ts=101, include_signals=False)
    zip_row = next(row for row in payload["instances"] if row["root"] == str(zip_root))
    assert zip_row["install_type"] == "unknown"
    assert "migration-source" not in zip_row["runtime_profile"]["operations"]


def test_reading_cached_context_never_creates_a_missing_inventory_key(tmp_path, monkeypatch):
    config, installs = populated(tmp_path, monkeypatch)
    key = Path(config.state_db_path).parent / "inventory-secrets.key"
    key.unlink()
    from mcd_agent.mautic_local_context import load_cached_install
    selected = load_cached_install(config, instance_uid=installs[0].instance_uid)
    assert not key.exists()
    assert selected.db is None
    assert cached_local_context(selected)["source_version"] == "7.2.3"


def test_missing_inventory_status_read_does_not_initialize_an_empty_cache(tmp_path):
    import sqlite3
    root = tmp_path / "not-created"
    with pytest.raises(sqlite3.Error):
        InstanceInventory(str(root / "state.db"), read_only=True)
    assert not root.exists()


def test_normal_cache_preserves_observed_health_scheme_port_and_base_path(tmp_path, monkeypatch):
    config, installs = populated(tmp_path, monkeypatch)
    root = Path(installs[0].root)
    local = root / "app/config/local.php"
    local.write_text(local.read_text().replace("'];", "', 'site_url' => 'http://127.0.0.1:8080/base'];"))
    with InstanceInventory(config.state_db_path) as inventory:
        inventory.rescan(config)
        selected = next(i for i in inventory.list_instances() if i.root == str(root))
    assert selected.mautic_context["health_url"] == "http://127.0.0.1:8080/base/s/login"
    local.write_text("must not be read during command admission")
    result = provide(config, selected.instance_uid, required_fields={"health_url"})
    assert result["health_url"] == "http://127.0.0.1:8080/base/s/login"


def test_domain_without_observed_url_does_not_invent_https_health_endpoint(tmp_path, monkeypatch):
    config, installs = populated(tmp_path, monkeypatch)
    selected = installs[0]
    selected.primary_domain = "fixture.invalid"
    with InstanceInventory(config.state_db_path) as inventory:
        with inventory.conn:
            inventory._upsert_install(selected)
    from mcd_agent.scenario_rules import ScenarioRulesError
    with pytest.raises(ScenarioRulesError, match="health_url_unavailable"):
        provide(config, selected.instance_uid, required_fields={"health_url"})


def test_normal_inventory_caches_actual_composer_path_commands_never_lookup_again(tmp_path, monkeypatch):
    binary = tmp_path / "composer-actual"
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o755)
    alias = tmp_path / "composer"
    alias.symlink_to(binary)
    monkeypatch.setattr("mcd_agent.install_readiness.shutil.which", lambda command: str(alias) if command == "composer" else None)
    config, installs = populated(tmp_path, monkeypatch)
    selected, neighbor = installs
    assert selected.mautic_context["composer_bin"] == str(binary)
    before = cached_local_context(neighbor)

    def forbidden(*args, **kwargs):
        pytest.fail("command attempted runtime discovery instead of its active cache")

    monkeypatch.setattr("mcd_agent.install_readiness.observed_executable_path", forbidden)
    monkeypatch.setattr("mcd_agent.install_readiness.shutil.which", forbidden)
    result = provide(config, selected.instance_uid, required_fields={"composer_bin"})
    assert result["composer_bin"] == str(binary)
    assert cached_local_context(neighbor) == before


def test_missing_cached_composer_fails_before_execution_but_zip_does_not_depend_on_it(tmp_path, monkeypatch):
    monkeypatch.setattr("mcd_agent.install_readiness.shutil.which", lambda command: None)
    config, installs = populated(tmp_path, monkeypatch)
    selected, neighbor = installs
    (Path(selected.root) / "composer.json").write_text('{"name":"mautic/recommended-project"}')
    with InstanceInventory(config.state_db_path) as inventory:
        inventory.rescan(config)
        selected = next(i for i in inventory.list_instances() if i.root == selected.root)
    assert selected.install_type == "composer"
    assert "composer_bin" not in selected.mautic_context
    from mcd_agent.scenario_rules import ScenarioRulesError
    with pytest.raises(ScenarioRulesError, match="scenario_context_composer_bin_unavailable"):
        provide(config, selected.instance_uid, required_fields={"composer_bin"})
    assert provide(config, neighbor.instance_uid, required_fields={"composer_bin"})["composer_bin"] == ""


@pytest.mark.parametrize("kind", ["directory", "not_executable", "missing"])
def test_normal_composer_observation_omits_unusable_executable(tmp_path, monkeypatch, kind):
    from mcd_agent.install_readiness import observed_executable_path
    binary = tmp_path / "composer"
    if kind == "directory":
        binary.mkdir()
    elif kind == "not_executable":
        binary.write_text("not executable")
        binary.chmod(0o644)
    monkeypatch.setattr("mcd_agent.install_readiness.shutil.which", lambda command: str(binary))
    assert observed_executable_path("composer") is None


def test_normal_upgrade_availability_waits_for_the_same_cached_dispatch_fields(tmp_path, monkeypatch):
    from mcd_agent.state_push import _runtime_profile_observation
    from mcd_agent.runtime_matrix import build_runtime_profile
    monkeypatch.setattr("mcd_agent.install_readiness.observed_executable_path", lambda command: None)
    config, installs = populated(tmp_path, monkeypatch)
    selected, neighbor = installs
    (Path(selected.root) / "composer.json").write_text('{"name":"mautic/recommended-project"}')
    with InstanceInventory(config.state_db_path) as inventory:
        inventory.rescan(config)
        selected = next(i for i in inventory.list_instances() if i.root == selected.root)
    # A verified host-loaded declaration alone cannot make missing local facts ready.
    row = {"rules": {"module": {"id": "mautic-upgrade", "capability": "apply"},
                     "context": {"bindings": {"composer": "selected_instance.composer_bin",
                                                "source": "selected_instance.source_version"}},
                     "applicability": {}}}
    monkeypatch.setattr("mcd_agent.operation_support_providers.scenario_operations", lambda cfg: [row])
    profile = build_runtime_profile(runtime="host", install_type="composer")
    assert profile.allows("core-upgrade")
    assert "core-upgrade" not in _runtime_profile_observation(config, selected, profile)["operations"]
    # ZIP has no mandatory Composer dependency despite the optional binding.
    zip_profile = build_runtime_profile(runtime="host", install_type="zip")
    assert "core-upgrade" in _runtime_profile_observation(config, neighbor, zip_profile)["operations"]

    binary = tmp_path / "actual-composer"
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o755)
    monkeypatch.setattr("mcd_agent.install_readiness.observed_executable_path", lambda command: str(binary))
    with InstanceInventory(config.state_db_path) as inventory:
        inventory.rescan(config)
        selected = next(i for i in inventory.list_instances() if i.root == selected.root)
    monkeypatch.setattr("mcd_agent.install_readiness.observed_executable_path", lambda *_: pytest.fail("command-time observation"))
    assert "core-upgrade" in _runtime_profile_observation(config, selected, profile)["operations"]
    # Manifest applicability remains the authority, even after the cache is complete.
    row["rules"]["applicability"]["conditions"] = [{"from": "selected_instance.source_version", "type": "semver", "minimum": "8.0.0"}]
    assert "core-upgrade" not in _runtime_profile_observation(config, selected, profile)["operations"]


def test_unsupported_runtime_profile_never_asks_for_upgrade_context(tmp_path, monkeypatch):
    from mcd_agent.state_push import _runtime_profile_observation
    from mcd_agent.runtime_matrix import build_runtime_profile
    monkeypatch.setattr("mcd_agent.mautic_upgrade_runtime.cached_applicability", lambda *_: pytest.fail("unsupported runtime context requested"))
    profile = build_runtime_profile(runtime="docker", install_type="composer", capabilities=["image-managed-upgrade"])
    assert "core-upgrade" not in _runtime_profile_observation(None, SimpleNamespace(instance_uid="unselected"), profile)["operations"]
