from types import SimpleNamespace
import socket
import tempfile
from pathlib import Path
import pytest
from mcd_agent.mautic_patch_fact_binding import (
    _resolved_local_table_prefix,
    _select_instance,
    bound_provider,
    discover_execution_context,
    validate_context,
)
from mcd_agent.mautic_patch_facts import PatchFactsError


def layout(path):
    for name in ("app", "plugins", "bin"):
        (path / name).mkdir(parents=True, exist_ok=True)
    (path / "bin/console").write_text("fixture")
    return path


def empty_fact_plan(root, prefix):
    return {
        "execution_context": {
            "instance_uid": "uid",
            "application_root": str(root),
            "table_prefix": prefix,
        },
        "patches": [],
        "run_id": "fixture-run",
        "source_version": "7.2.2",
        "target_version": "7.2.3",
        "trigger": "operator",
        "phase": "post_source_install",
    }


def stub_read_only_database(monkeypatch, calls):
    monkeypatch.setattr(
        "pymysql.connect",
        lambda **kwargs: calls.append(kwargs) or SimpleNamespace(close=lambda: None),
    )
    monkeypatch.setattr(
        "mcd_agent.mautic_patch_fact_binding.ReadOnlyObserver",
        lambda *_args: SimpleNamespace(
            observe=lambda predicates: {
                "database_identity": {"database_name": "fixture_db"},
                "facts": [],
            }
        ),
    )


@pytest.mark.parametrize("relative", ["", "docroot", "public"])
def test_selected_root_ignores_unrelated_legacy_missing_and_malformed_layouts(tmp_path, relative):
    project = tmp_path / "selected"
    app = layout(project / relative)
    sibling = tmp_path / "other"
    (sibling / "app").mkdir(parents=True)
    legacy = tmp_path / "legacy"
    (legacy / "app").mkdir(parents=True)
    selected = SimpleNamespace(root=str(project), instance_uid="selected-uid")
    foreign = [SimpleNamespace(root=str(path), instance_uid="foreign-uid") for path in
               (sibling, legacy, tmp_path / "missing", layout(tmp_path / "valid-other"))]
    actual, root = _select_instance([*foreign, selected], str(app))
    assert actual is selected
    assert root == app


def test_foreign_root_is_never_selected_even_with_matching_uid(tmp_path):
    selected = layout(tmp_path / "selected")
    other = layout(tmp_path / "other")
    with pytest.raises(PatchFactsError, match="ambiguous"):
        _select_instance([SimpleNamespace(root=str(other), instance_uid="same-uid")], str(selected))


def test_two_owner_roots_for_one_application_are_ambiguous(tmp_path):
    project = tmp_path / "project"
    app = layout(project / "docroot")
    with pytest.raises(PatchFactsError, match="ambiguous"):
        _select_instance([SimpleNamespace(root=str(project)), SimpleNamespace(root=str(app))], str(app))


def test_malformed_records_fail_closed_with_stable_error():
    with pytest.raises(PatchFactsError, match="records_invalid"):
        validate_context({"patches": ["not-a-record"]})


@pytest.mark.parametrize("prefix", ["", "ss_"])
def test_resolve_context_binds_discovered_prefix(tmp_path, monkeypatch, prefix):
    root = layout(tmp_path / "selected")
    db = SimpleNamespace(table_prefix=prefix, name="fixture_db")
    install = SimpleNamespace(root=str(root), instance_uid="uid", db=db, local_php_path="fixture.php")
    config = SimpleNamespace(discovery_roots=[], exclude_path_contains=[], supported_mautic_majors=[], custom_instances=[])
    monkeypatch.setattr("mcd_agent.discovery.discover_mautic", lambda *args: [install])
    monkeypatch.setattr("mcd_agent.localphp.parse_local_php", lambda path: {"db_table_prefix": prefix, "db_name": "fixture_db"})
    assert discover_execution_context(config, install) == {
        "instance_uid": "uid", "application_root": str(root), "table_prefix": prefix}
    monkeypatch.setattr("mcd_agent.localphp.parse_local_php", lambda path: {"db_name": "fixture_db"})
    if prefix == "":
        assert discover_execution_context(config, install) == {
            "instance_uid": "uid", "application_root": str(root), "table_prefix": ""}
    else:
        assert discover_execution_context(config, install) is None
    monkeypatch.setattr(
        "mcd_agent.localphp.parse_local_php",
        lambda path: {"db_table_prefix": None, "db_name": "fixture_db"},
    )
    if prefix == "":
        assert discover_execution_context(config, install) == {
            "instance_uid": "uid", "application_root": str(root), "table_prefix": ""}
    else:
        assert discover_execution_context(config, install) is None


@pytest.mark.parametrize(
    ("local", "discovered", "expected"),
    [
        ({}, "", ""),
        ({"db_table_prefix": None}, "", ""),
        ({"db_table_prefix": ""}, "", ""),
        ({"db_table_prefix": "ss_"}, "ss_", "ss_"),
        ({}, "ss_", None),
        ({"db_table_prefix": None}, "ss_", None),
        ({"db_table_prefix": "other_"}, "ss_", None),
        ({"db_table_prefix": "invalid-prefix"}, "invalid-prefix", None),
    ],
)
def test_local_prefix_omission_is_valid_only_for_authoritative_empty_discovery(local, discovered, expected):
    assert _resolved_local_table_prefix(local, discovered) == expected


@pytest.mark.parametrize(
    ("discovered_prefix", "local_prefix"),
    [("", None), ("", "missing"), ("ss_", "ss_")],
)
def test_db_bound_provider_uses_same_fail_closed_prefix_normalizer(
        tmp_path, monkeypatch, discovered_prefix, local_prefix):
    root = layout(tmp_path / "selected")
    db = SimpleNamespace(table_prefix=discovered_prefix, name="fixture_db",
                         host="127.0.0.1", port=3306,
                         user="fixture", password="secret")
    install = SimpleNamespace(root=str(root), instance_uid="uid", db=db, local_php_path="fixture.php")
    config = SimpleNamespace(discovery_roots=[], exclude_path_contains=[], supported_mautic_majors=[],
                             custom_instances=[], mcc_host_name="")
    monkeypatch.setattr("mcd_agent.discovery.discover_mautic", lambda *args: [install])
    local = {"db_name": "fixture_db"}
    if local_prefix != "missing":
        local["db_table_prefix"] = local_prefix
    monkeypatch.setattr("mcd_agent.localphp.parse_local_php", lambda path: local)
    monkeypatch.setattr("mcd_agent.mautic_patch_fact_binding.validate_context", lambda plan: None)
    calls = []
    stub_read_only_database(monkeypatch, calls)
    observe = bound_provider(config, str(root))
    receipt = observe(empty_fact_plan(root, discovered_prefix), "status", "post_source_install")
    assert receipt["records"] == {}
    assert calls[-1]["host"] == "127.0.0.1"
    assert calls[-1]["port"] == 3306
    assert "unix_socket" not in calls[-1]
    assert receipt["observation_binding"]["database_transport"] == {
        "transport": "tcp", "host": "127.0.0.1", "port": 3306}


@pytest.mark.parametrize("local_prefix", [None, "", "other_", "invalid-prefix"])
def test_db_bound_provider_requires_explicit_exact_nonempty_prefix(tmp_path, monkeypatch, local_prefix):
    root = layout(tmp_path / "selected")
    db = SimpleNamespace(table_prefix="ss_", name="fixture_db")
    install = SimpleNamespace(root=str(root), instance_uid="uid", db=db, local_php_path="fixture.php")
    config = SimpleNamespace(discovery_roots=[], exclude_path_contains=[], supported_mautic_majors=[],
                             custom_instances=[], mcc_host_name="")
    monkeypatch.setattr("mcd_agent.discovery.discover_mautic", lambda *args: [install])
    monkeypatch.setattr(
        "mcd_agent.localphp.parse_local_php",
        lambda path: {"db_table_prefix": local_prefix, "db_name": "fixture_db"},
    )
    monkeypatch.setattr("mcd_agent.mautic_patch_fact_binding.validate_context", lambda plan: None)
    observe = bound_provider(config, str(root))
    with pytest.raises(PatchFactsError, match="fact_local_database_binding_unknown"):
        observe({"execution_context": {"instance_uid": "uid", "application_root": str(root),
                                        "table_prefix": "ss_"}, "patches": []},
                "status", "post_source_install")


def test_db_bound_provider_localhost_uses_socket_and_detects_binding_drift(tmp_path, monkeypatch):
    root = layout(tmp_path / "selected")
    db = SimpleNamespace(table_prefix="", name="fixture_db", host="localhost", port=3306,
                         user="fixture", password="secret")
    install = SimpleNamespace(root=str(root), instance_uid="uid", db=db, local_php_path="fixture.php")
    config = SimpleNamespace(discovery_roots=[], exclude_path_contains=[], supported_mautic_majors=[],
                             custom_instances=[], mcc_host_name="")
    monkeypatch.setattr("mcd_agent.discovery.discover_mautic", lambda *args: [install])
    monkeypatch.setattr(
        "mcd_agent.localphp.parse_local_php",
        lambda path: {"db_table_prefix": None, "db_name": "fixture_db"},
    )
    monkeypatch.setattr("mcd_agent.mautic_patch_fact_binding.validate_context", lambda plan: None)
    calls = []
    stub_read_only_database(monkeypatch, calls)
    with tempfile.TemporaryDirectory(prefix="mcd-mysql-", dir="/tmp") as directory:
        first_path = Path(directory) / "mysqld.sock"
        second_path = Path(directory) / "mysql.sock"
        first = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        second = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        first.bind(str(first_path))
        second.bind(str(second_path))
        candidates = [str(first_path)]
        monkeypatch.setattr("mcd_agent.mysql_transport._system_socket_paths", lambda: list(candidates))
        try:
            observe = bound_provider(config, str(root))
            receipt = observe(empty_fact_plan(root, ""), "status", "post_source_install")
            assert calls[-1]["unix_socket"] == str(first_path.resolve())
            assert "host" not in calls[-1]
            transport = receipt["observation_binding"]["database_transport"]
            assert transport["transport"] == "unix_socket"
            assert transport["socket_path"] == str(first_path.resolve())
            candidates[:] = [str(second_path)]
            with pytest.raises(PatchFactsError, match="fact_local_connection_binding_drift"):
                observe(empty_fact_plan(root, ""), "apply", "post_source_install")
        finally:
            first.close()
            second.close()


def test_db_bound_provider_localhost_missing_socket_fails_closed(tmp_path, monkeypatch):
    root = layout(tmp_path / "selected")
    db = SimpleNamespace(table_prefix="", name="fixture_db", host="localhost", port=3306,
                         user="fixture", password="secret")
    install = SimpleNamespace(root=str(root), instance_uid="uid", db=db, local_php_path="fixture.php")
    config = SimpleNamespace(discovery_roots=[], exclude_path_contains=[], supported_mautic_majors=[],
                             custom_instances=[], mcc_host_name="")
    monkeypatch.setattr("mcd_agent.discovery.discover_mautic", lambda *args: [install])
    monkeypatch.setattr(
        "mcd_agent.localphp.parse_local_php",
        lambda path: {"db_table_prefix": "", "db_name": "fixture_db"},
    )
    monkeypatch.setattr("mcd_agent.mautic_patch_fact_binding.validate_context", lambda plan: None)
    monkeypatch.setattr("mcd_agent.mysql_transport._system_socket_paths", lambda: [])
    observe = bound_provider(config, str(root))
    with pytest.raises(PatchFactsError, match="mysql_localhost_socket_unavailable"):
        observe(empty_fact_plan(root, ""), "status", "post_source_install")


def test_resolve_context_never_invents_legacy_identity():
    assert discover_execution_context(SimpleNamespace(), SimpleNamespace(instance_uid="uid")) is None
