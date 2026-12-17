import json
import sys
from copy import deepcopy

from mcd_agent.operation_support import NativeOperation, collect_operation_support


def test_native_support_is_backed_by_the_real_handler_and_accepted_cli():
    from mcd_agent.cli import _build_parser
    result = collect_operation_support(None)
    assert result["status"] == "ok" and result["complete"] is True
    row = result["operations"][0]
    assert row["operation_id"] == "mautic-image-install:fresh_install" and row["provider"] == "native"
    assert row["binding"] == {"handler": "mcd_agent.mautic_image_install:install_from_image"}
    command = row["command"]
    argv = command["tokens"] + command["fixed_arguments"]
    for item in command["inputs"]["required"] + command["inputs"]["optional"]:
        argv.append(item["flag"])
        if item["type"] != "boolean":
            argv.append("fixture")
    args = _build_parser().parse_args(argv)
    assert args.instance_uid == "fixture" and args.instance_code == "fixture"
    assert args.own_mail and args.no_certbot and args.yes
    assert command["metadata_arguments"] == []


def test_native_registry_has_no_scenario_provider_or_loader():
    from mcd_agent import operation_support_providers as providers
    assert not hasattr(providers, "scenario_operations")
    assert collect_operation_support(None)["operations"][0]["provider"] == "native"


def test_missing_native_handler_is_not_support():
    row = NativeOperation("mautic-image-install:fresh_install", None, {})
    result = collect_operation_support(None, native=[row])
    assert result["operations"] == []
    assert result["errors"] == ["operation_support_native_handler_invalid"]


def test_duplicate_native_registration_does_not_choose_a_fallback():
    from mcd_agent.operation_support_providers import native_operations
    row = native_operations()[0]
    result = collect_operation_support(None, native=[row, row])
    assert result["operations"] == [] and result["errors"] == ["operation_support_ambiguous"]


def test_native_input_metadata_cannot_override_executor_flags():
    from mcd_agent.operation_support_providers import native_operations
    original = native_operations()[0]
    command = deepcopy(original.command)
    command["inputs"]["required"][0]["flag"] = "--config"
    row = NativeOperation(original.operation_id, original.handler, command)
    assert collect_operation_support(None, native=[row])["operations"] == []


def test_unknown_operation_is_explicitly_not_supported():
    result = collect_operation_support(None, operation="not_installed")
    assert result["operations"] == [] and result["errors"] == ["operation_not_supported"]


def test_native_discovery_cli_does_not_migrate_or_recover_config(tmp_path, monkeypatch, capsys):
    from mcd_agent import cli
    config = tmp_path / "operator.toml"
    raw = b"[legacy]\noperator_value = true\n"
    config.write_bytes(raw)
    monkeypatch.setattr(cli, "load_config", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("no config mutation")))
    monkeypatch.setattr(sys, "argv", ["mcd-cli", "operation-support", "--config", str(config), "--json"])
    assert cli.main() == 0
    report = json.loads(capsys.readouterr().out)
    assert report["operations"][0]["provider"] == "native"
    assert config.read_bytes() == raw


def _scoped_fixture(tmp_path):
    import sqlite3
    from types import SimpleNamespace
    root = tmp_path / "selected"
    root.mkdir()
    db = tmp_path / "state.db"
    connection = sqlite3.connect(db)
    connection.execute("CREATE TABLE instances (instance_uid TEXT,root TEXT,primary_domain TEXT,install_type TEXT,runtime TEXT,runtime_capabilities_json TEXT)")
    connection.execute("INSERT INTO instances VALUES (?,?,?,?,?,?)", ("selected",str(root),"selected.example.invalid","composer","host","[]"))
    connection.commit()
    connection.close()
    return SimpleNamespace(state_db_path=str(db)),root


def test_scoped_upgrade_uses_actual_native_handler_and_inventory_root(tmp_path, monkeypatch):
    from mcd_agent import mautic_version_cache
    from mcd_agent.cli import _build_parser
    monkeypatch.setattr(mautic_version_cache, "read_mautic_version_evidence_read_only", lambda _: {"version":"7.2.3"})
    cfg,root = _scoped_fixture(tmp_path)
    before = __import__("pathlib").Path(cfg.state_db_path).read_bytes()
    report = collect_operation_support(cfg,instance_uid="selected",expected_root=str(root),expected_domain="selected.example.invalid")
    assert report["scope"] == "instance"
    row, = [item for item in report["operations"] if item["operation_id"] == "mautic-upgrade:apply"]
    assert row["operation_id"] == "mautic-upgrade:apply"
    assert row["binding"]["handler"] == "mcd_agent.mautic_upgrade:run_upgrade_apply"
    assert row["command"]["fixed_arguments"][-2:] == ["--root",str(root)]
    argv = row["command"]["tokens"] + row["command"]["fixed_arguments"] + ["--target","7.2.4"]
    parsed = _build_parser().parse_args(argv)
    assert parsed.root == str(root) and parsed.target == "7.2.4" and parsed.op == "apply"
    assert __import__("pathlib").Path(cfg.state_db_path).read_bytes() == before
    assert not list(tmp_path.glob("*secrets*"))


def test_scoped_missing_or_mismatch_never_falls_back_to_host_support(tmp_path):
    cfg,root = _scoped_fixture(tmp_path)
    for query in ({"instance_uid":"missing"},{"instance_uid":"selected","expected_root":str(tmp_path/"neighbor")},{"instance_uid":"selected","expected_domain":"neighbor.example.invalid"}):
        report = collect_operation_support(cfg,**query)
        assert report["status"] == "failed" and report["operations"] == []


def test_native_instance_declarations_all_match_real_cli_without_execution(tmp_path, monkeypatch):
    from mcd_agent import mautic_version_cache
    from mcd_agent.cli import _build_parser
    monkeypatch.setattr(mautic_version_cache,"read_mautic_version_evidence_read_only",lambda _: {"version":"7.2.3"})
    cfg,root = _scoped_fixture(tmp_path)
    report=collect_operation_support(cfg,instance_uid="selected")
    ids={row["operation_id"] for row in report["operations"]}
    assert {"mautic-console:segment_update","mautic-console:campaign_rebuild","mautic-console:campaign_trigger","mautic-console:import_run","mautic-console:cache_clear","mautic-console:cache_warmup","mautic-cache:hard","mautic-admin:reset_password","mautic-plugins:inventory","mautic-plugins:enqueue","mautic-permissions:fix","mautic-backup:instance_run","instance-migration:source_quiesce","instance-migration:source_restore","instance-migration:source_finalize","mautic-upgrade:apply"} <= ids
    assert "mautic-delete:delete" not in ids
    assert report["errors"] == []
    for row in report["operations"]:
        command=row["command"]
        argv=command["tokens"]+command["fixed_arguments"]
        for item in command["inputs"]["required"]+command["inputs"]["optional"]:
            argv.append(item["flag"])
            if item["type"] != "boolean":
                argv.append("123" if item["name"]=="instance_id" else "install" if item["name"]=="action" else "7.2.4" if item["name"]=="target" else "fixture")
        args=_build_parser().parse_args(argv)
        assert getattr(args,"root",None)==str(root) or getattr(args,"instance_uid",None)=="selected"


def test_artifact_delete_descriptor_preserves_exact_native_identity_flags(tmp_path,monkeypatch):
    from mcd_agent import mautic_version_cache
    from mcd_agent.instance_identity import write_instance_identity,write_instance_state
    from mcd_agent.cli import _build_parser
    monkeypatch.setattr(mautic_version_cache,"read_mautic_version_evidence_read_only",lambda _: {"version":"7.2.3"})
    cfg,root = _scoped_fixture(tmp_path)
    write_instance_identity(root,instance_uid="selected",instance_code="0000m",primary_domain="selected.example.invalid")
    write_instance_state(root,profile="artifact",instance_uid="selected",instance_code="0000m",primary_domain="selected.example.invalid",ownership_confirmed=True)
    report=collect_operation_support(cfg,instance_uid="selected")
    row, = report["operations"]
    assert row["operation_id"]=="mautic-delete:delete"
    args=_build_parser().parse_args(row["command"]["tokens"]+row["command"]["fixed_arguments"]+["--delete-files","--dry-run"])
    assert args.root==str(root) and args.instance_uid=="selected" and args.instance_code=="0000m" and args.instance_state=="artifact" and args.dry_run


def test_normal_inventory_refresh_restores_native_migration_support(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from mcd_agent.inventory import InstanceInventory
    from test_mautic_patch_context import fixture

    _, roots = fixture(tmp_path, monkeypatch)
    composer, zip_root = roots
    (composer / "composer.json").write_text('{"name":"mautic/recommended-project"}')
    for root in roots:
        (root / "app/config/local.php").unlink()
        (root / "config").mkdir()
        (root / "config/local.php").write_text("<?php $parameters = [];")
        (root / "composer.lock").write_text('{"packages":[{"name":"mautic/core-lib","version":"7.1.3"}]}')
        (root / "app/release_metadata.json").write_text('{"version":"7.1.3"}')
    config = SimpleNamespace(
        state_db_path=str(tmp_path / "state.sqlite"),
        discovery_roots=[str(root) for root in roots],
        exclude_path_contains=[],
        supported_mautic_majors=[5, 7],
        custom_instances=[],
    )
    expected_migration = {
        "instance-migration:source_quiesce",
        "instance-migration:source_restore",
        "instance-migration:source_finalize",
    }
    expected_types = {str(composer): "composer", str(zip_root): "zip"}

    with InstanceInventory(config.state_db_path) as inventory:
        assert inventory.rescan(config) == len(roots)
        with inventory.conn:
            inventory.conn.execute("UPDATE instances SET install_type=NULL")
        for install in inventory.list_instances():
            report = collect_operation_support(config, instance_uid=install.instance_uid)
            assert not expected_migration.intersection(row["operation_id"] for row in report["operations"])

        assert inventory.rescan(config) == len(roots)
        for install in inventory.list_instances():
            report = collect_operation_support(config, instance_uid=install.instance_uid, expected_root=install.root)
            assert report["status"] == "ok" and report["errors"] == []
            assert report["instance"]["install_type"] == expected_types[install.root]
            assert expected_migration <= {row["operation_id"] for row in report["operations"]}

        (zip_root / "app/release_metadata.json").unlink()
        (zip_root / "composer.lock").unlink()
        assert inventory.rescan(config) == len(roots)
        unrecognized = next(install for install in inventory.list_instances() if install.root == str(zip_root))
        report = collect_operation_support(config, instance_uid=unrecognized.instance_uid)
        assert not report["instance"]["install_type"]
        assert not expected_migration.intersection(row["operation_id"] for row in report["operations"])
