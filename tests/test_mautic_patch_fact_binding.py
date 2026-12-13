from types import SimpleNamespace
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


def cached_record(root, db, prefix):
    return SimpleNamespace(root=str(root), instance_uid="uid", db=db,
        console_path=str(root / "bin/console"), mautic_context={
            "schema": "mcd-mautic-local-context-v2", "source_version": "7.2.3",
            "context": {"local_instance_uid": "uid", "application_root": str(root), "table_prefix": prefix},
            "layout": {"project_root": str(root), "application_root_relative": ".", "console_relative_path": "bin/console"}})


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
    ("discovered_prefix", "local_prefix", "db_host"),
    [("", None, "localhost"), ("", "missing", "127.0.0.1"), ("ss_", "ss_", "db.internal")],
)
def test_db_bound_provider_uses_same_fail_closed_prefix_normalizer(
        tmp_path, monkeypatch, discovered_prefix, local_prefix, db_host):
    root = layout(tmp_path / "selected")
    db = SimpleNamespace(table_prefix=discovered_prefix, name="fixture_db",
                         host=db_host, port=3306,
                         user="fixture", password="secret")
    install = cached_record(root, db, discovered_prefix)
    config = SimpleNamespace(discovery_roots=[], exclude_path_contains=[], supported_mautic_majors=[],
                             custom_instances=[], mcc_host_name="")
    monkeypatch.setattr("mcd_agent.mautic_local_context.load_cached_install", lambda *a, **k: install)
    monkeypatch.setattr("mcd_agent.discovery.discover_mautic", lambda *a: pytest.fail("must read cache"))
    monkeypatch.setattr("mcd_agent.localphp.parse_local_php", lambda *a: pytest.fail("must not recollect PHP config"))
    monkeypatch.setattr("mcd_agent.mautic_patch_fact_binding.validate_context", lambda plan: None)
    connections = []
    monkeypatch.setattr(
        "mcd_agent.db.MauticDB._connect",
        lambda runtime_db: connections.append(runtime_db.cfg) or SimpleNamespace(close=lambda: None),
    )
    monkeypatch.setattr(
        "pymysql.connect",
        lambda **kwargs: pytest.fail("patch observer opened a parallel PyMySQL connection"),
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
    observe = bound_provider(config, str(root))
    receipt = observe({"execution_context": {"instance_uid": "uid", "application_root": str(root),
                                              "table_prefix": discovered_prefix}, "patches": [],
                       "run_id": "fixture-run", "source_version": "7.2.2",
                       "target_version": "7.2.3", "trigger": "operator",
                       "phase": "post_source_install"},
                      "status", "post_source_install")
    assert receipt["records"] == {}
    assert connections == [db]


@pytest.mark.parametrize("local_prefix", [None, "", "other_", "invalid-prefix"])
def test_db_bound_provider_rejects_unknown_or_conflicting_cached_prefix(tmp_path, monkeypatch, local_prefix):
    root = layout(tmp_path / "selected")
    db = SimpleNamespace(table_prefix="ss_", name="fixture_db")
    install = cached_record(root, db, local_prefix)
    config = SimpleNamespace(discovery_roots=[], exclude_path_contains=[], supported_mautic_majors=[],
                             custom_instances=[], mcc_host_name="")
    monkeypatch.setattr("mcd_agent.mautic_local_context.load_cached_install", lambda *a, **k: install)
    monkeypatch.setattr("mcd_agent.discovery.discover_mautic", lambda *a: pytest.fail("must read cache"))
    monkeypatch.setattr("mcd_agent.localphp.parse_local_php", lambda *a: pytest.fail("must not recollect PHP config"))
    monkeypatch.setattr("mcd_agent.mautic_patch_fact_binding.validate_context", lambda plan: None)
    observe = bound_provider(config, str(root))
    with pytest.raises(PatchFactsError, match="fact_cached_context_invalid"):
        observe({"execution_context": {"instance_uid": "uid", "application_root": str(root),
                                        "table_prefix": "ss_"}, "patches": []},
                "status", "post_source_install")


def test_resolve_context_never_invents_legacy_identity():
    assert discover_execution_context(SimpleNamespace(), SimpleNamespace(instance_uid="uid")) is None
