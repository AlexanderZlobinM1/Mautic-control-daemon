from copy import deepcopy
from types import SimpleNamespace

from mcd_agent.operation_support import NativeOperation, collect_operation_support


def native_handler():
    raise AssertionError("support discovery must not execute a handler")


def declaration():
    return NativeOperation("fixture:fresh_install", native_handler, {
        "tokens": ["native-fixture", "install"],
        "inputs": {"required": [{"name": "domain", "flag": "--domain", "type": "string"}],
                   "optional": [{"name": "own_mail", "flag": "--own-mail", "type": "boolean"}]},
        "fixed_arguments": ["--yes", "--json"], "metadata_arguments": [],
    })


def record(tmp_path):
    import hashlib, json
    catalog = tmp_path / "catalog.json"
    catalog.write_text(json.dumps({"publication":{}, "files":[]}))
    catalog_digest = hashlib.sha256(catalog.read_bytes()).hexdigest()
    return {"scenario_id": "fixture", "scenario_revision": "1.0.0", "catalog_sha256": catalog_digest, "catalog_path": str(catalog), "bundle_manifest_sha256": "d" * 64,
            "rules_sha256": "b" * 64, "rules": {
                "module": {"id": "fixture", "capability": "fresh_install"}, "applicability": {},
                "command": {"tokens": ["external-fixture", "apply"], "inputs": {
                    "required": [{"name": "domain", "flag": "--domain", "type": "string"}],
                    "optional": [], "forbidden_caller_arguments": ["--root"]}},
                "argv_translation": {"executable": {"sha256": "c" * 64}}}}


def test_native_report_comes_from_a_callable_and_does_not_execute_it():
    result = collect_operation_support(None, native=[declaration()], scenarios=[])
    assert result["status"] == "ok" and result["complete"] is True
    assert result["operations"][0]["provider"] == "native"
    assert result["operations"][0]["binding"]["handler"].endswith(":native_handler")
    assert result["operations"][0]["command"]["inputs"]["optional"][0]["type"] == "boolean"


def test_ready_scenario_report_preserves_the_local_pin_and_declared_command(tmp_path):
    result = collect_operation_support(None, native=[], scenarios=[record(tmp_path)])
    row = result["operations"][0]
    assert row["operation_id"] == "fixture:fresh_install" and row["provider"] == "scenario"
    assert row["command"]["tokens"] == ["external-fixture", "apply"]
    assert row["command"]["metadata_arguments"] == [{"flag": "--scenario-catalog-sha256", "value": "sha256:" + record(tmp_path)["catalog_sha256"]}]
    assert set(row["command"]["inputs"]) == {"required", "optional"}


def test_duplicate_implementations_do_not_choose_a_provider_or_fall_back(tmp_path):
    result = collect_operation_support(None, native=[declaration()], scenarios=[record(tmp_path)])
    assert result["operations"] == [] and result["errors"] == ["operation_support_ambiguous"]


def test_different_modules_with_the_same_capability_do_not_collide(tmp_path):
    first, second = record(tmp_path), record(tmp_path)
    second["scenario_id"] = second["rules"]["module"]["id"] = "other"
    second["rules"]["command"]["tokens"] = ["other-fixture", "apply"]
    result = collect_operation_support(None, native=[], scenarios=[first, second])
    assert [row["operation_id"] for row in result["operations"]] == ["fixture:fresh_install", "other:fresh_install"]
    assert result["errors"] == []


def test_missing_or_unavailable_operation_is_an_explicit_empty_response():
    result = collect_operation_support(None, native=[], scenarios=[], operation="fresh_install")
    assert result["operations"] == [] and result["errors"] == ["operation_not_supported"]


def test_future_rules_do_not_claim_support_in_this_runtime(tmp_path):
    row = record(tmp_path)
    row["rules"]["applicability"] = {"minimum_agent_version": "99.0.0"}
    assert collect_operation_support(None, native=[], scenarios=[row])["operations"] == []


def test_bad_flags_and_duplicate_inputs_cannot_be_advertised(tmp_path):
    row = record(tmp_path)
    row["rules"]["command"]["inputs"]["required"][0]["flag"] = "--config"
    assert collect_operation_support(None, native=[], scenarios=[row])["operations"] == []
    row = record(tmp_path)
    row["rules"]["command"]["inputs"]["optional"] = deepcopy(row["rules"]["command"]["inputs"]["required"])
    assert collect_operation_support(None, native=[], scenarios=[row])["operations"] == []


def test_provider_failure_never_retains_an_old_ready_report(monkeypatch):
    from mcd_agent import operation_support_providers as providers
    monkeypatch.setattr(providers, "scenario_operations", lambda _cfg: (_ for _ in ()).throw(OSError("private details")))
    result = collect_operation_support(None)
    assert result == {"schema": "mcd-operation-support-v1", "contract_version": "1.0", "status": "failed",
                      "complete": True, "scope": "host", "instance": None, "operations": [], "errors": ["operation_support_registry_unavailable"]}


def test_actual_local_closure_is_required_and_corruption_withdraws_support(tmp_path, monkeypatch):
    from test_scenario_generic_execution import _bundle
    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("no network")))
    empty = SimpleNamespace(mcd_install_dir=str(tmp_path / "mcd"))
    assert collect_operation_support(empty)["operations"] == []
    cfg, directory, _root, count, _job = _bundle(tmp_path, monkeypatch)
    ready = collect_operation_support(cfg)
    assert [row["operation_id"] for row in ready["operations"]] == ["sample-scenario:apply"]
    original = (directory / "scenario.py").read_bytes()
    (directory / "scenario.py").write_bytes(original + b"# corruption\n")
    assert collect_operation_support(cfg)["operations"] == []
    (directory / "scenario.py").write_bytes(original)
    assert collect_operation_support(cfg)["operations"] == ready["operations"]
    assert not count.exists()


def test_readonly_cli_never_loads_migrates_or_recovers_operator_config(tmp_path, monkeypatch, capsys):
    import sys
    from mcd_agent import cli
    config = tmp_path / "operator.toml"
    before = b"[legacy]\noperator_value = true\n"
    config.write_bytes(before)
    monkeypatch.setattr(cli, "load_config", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("no config mutation")))
    monkeypatch.setattr(sys, "argv", ["mcd-cli", "operation-support", "--config", str(config), "--json"])
    assert cli.main() == 0
    import json
    assert json.loads(capsys.readouterr().out)["schema"] == "mcd-operation-support-v1"
    assert config.read_bytes() == before


def instance_fixture(tmp_path, uid="selected"):
    import sqlite3
    root = tmp_path / uid
    root.mkdir()
    path = tmp_path / "state.db"
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE IF NOT EXISTS instances (instance_uid TEXT, root TEXT, primary_domain TEXT, install_type TEXT, runtime TEXT, runtime_capabilities_json TEXT)")
    connection.execute("INSERT INTO instances VALUES (?,?,?,?,?,?)", (uid, str(root), uid + ".example.invalid", "composer", "host", "[]"))
    connection.commit()
    connection.close()
    return SimpleNamespace(state_db_path=str(path), mcd_install_dir=str(tmp_path / "mcd")), root


def test_scoped_support_checks_only_selected_instance_and_applies_actual_rules(tmp_path, monkeypatch):
    from mcd_agent import mautic_version_cache
    from mcd_agent.operation_support import collect_operation_support
    cfg, root = instance_fixture(tmp_path)
    instance_fixture(tmp_path, "neighbor")
    observed = []
    def evidence(path):
        observed.append(path)
        assert path == str(root)
        return "7.2.3"
    monkeypatch.setattr(mautic_version_cache, "read_cached_mautic_version", evidence)
    monkeypatch.setattr(mautic_version_cache, "read_mautic_version_evidence_read_only", lambda _: pytest.fail("must use cache"))
    row = record(tmp_path)
    row["rules"]["applicability"]["conditions"] = [{"from": "selected_instance.source_version", "type": "semver", "minimum": "7.2.0", "maximum_exclusive": "7.3.0"}]
    before = __import__("pathlib").Path(cfg.state_db_path).read_bytes()
    result = collect_operation_support(cfg, native=[], scenarios=[row], instance_uid="selected", expected_root=str(root), expected_domain="selected.example.invalid")
    assert result["scope"] == "instance" and result["instance"]["instance_uid"] == "selected"
    assert result["instance"]["source_version"] == "7.2.3"
    assert len(result["operations"]) == 1 and observed == [str(root)]
    row["rules"]["applicability"]["conditions"][0]["minimum"] = "7.3.0"
    assert collect_operation_support(cfg, native=[], scenarios=[row], instance_uid="selected")["operations"] == []
    assert __import__("pathlib").Path(cfg.state_db_path).read_bytes() == before
    assert not list(tmp_path.glob("*secrets*"))


def test_missing_or_mismatched_selection_cannot_advertise_host_handlers(tmp_path):
    cfg, root = instance_fixture(tmp_path)
    for selector in ({"instance_uid": "absent"}, {"instance_uid": "selected", "expected_root": str(tmp_path / "neighbor")},
                     {"instance_uid": "selected", "expected_domain": "neighbor.example.invalid"}, {"expected_root": str(root)}):
        result = collect_operation_support(cfg, native=[declaration()], scenarios=[], **selector)
        assert result["status"] == "failed" and result["operations"] == []
    cfg.state_db_path = str(tmp_path / "does-not-exist.db")
    assert collect_operation_support(cfg, native=[], scenarios=[], instance_uid="selected")["status"] == "failed"
    assert not __import__("pathlib").Path(cfg.state_db_path).exists()


def test_native_scoped_descriptor_binds_root_from_inventory_not_the_caller(tmp_path, monkeypatch):
    from mcd_agent import mautic_version_cache
    monkeypatch.setattr(mautic_version_cache, "read_mautic_version_evidence_read_only", lambda _: {"version": "7.2.3"})
    cfg, root = instance_fixture(tmp_path)
    command = deepcopy(declaration().command)
    command["inputs"]["required"] = [{"name": "root", "flag": "--root", "type": "path"}]
    operation = NativeOperation("fixture:upgrade", native_handler, command, scope="instance", runtime_operation="core-upgrade", instance_bindings={"root": "application_root"})
    assert collect_operation_support(cfg, native=[operation], scenarios=[])["operations"] == []
    row = collect_operation_support(cfg, native=[operation], scenarios=[], instance_uid="selected")["operations"][0]
    assert row["command"]["inputs"]["required"] == []
    assert row["command"]["fixed_arguments"][-2:] == ["--root", str(root)]


def test_local_defaults_and_receipt_follow_verified_local_cache_without_central_catalog(tmp_path, monkeypatch):
    import hashlib
    import json
    from test_scenario_generic_execution import _bundle
    from mcd_agent.scenario_rules import load_local_command_rules
    cfg, directory, _root, count, _job = _bundle(tmp_path, monkeypatch)
    path = directory / "standalone-manifest.json"
    manifest = json.loads(path.read_bytes())
    policy_path = directory / "runtime-policy.json"
    policy_path.write_text(json.dumps({"schema": "mcc-scenario-input-defaults-v1", "values": {"mode": "success"}}))
    reference = {"path": policy_path.name, "sha256": hashlib.sha256(policy_path.read_bytes()).hexdigest(), "size": policy_path.stat().st_size}
    manifest["files"].append(reference)
    manifest["publication"]["input_defaults"] = reference
    path.write_text(json.dumps(manifest))
    result = collect_operation_support(cfg)
    row = result["operations"][0]
    assert row["context"]["input_defaults"] == {"mode": "success"}
    assert row["context"]["receipt"]["schema"] == "mcd-self-hosted-terminal-receipt-v2"
    assert row["binding"]["bundle_manifest_sha256"] == "sha256:" + load_local_command_rules(cfg)[0]["bundle_manifest_sha256"]
    assert not count.exists()
    policy_path.write_text("corrupt")
    assert collect_operation_support(cfg)["operations"] == []


def test_executable_path_default_resolves_alternatives_symlink(tmp_path, monkeypatch):
    import hashlib
    import json
    from test_scenario_generic_execution import _bundle

    cfg, directory, _root, _count, _job = _bundle(tmp_path, monkeypatch)
    real = tmp_path / "real-runner"
    real.write_text("#!/bin/sh\n", encoding="utf-8")
    real.chmod(0o700)
    linked = tmp_path / "runner-bin"
    linked.symlink_to(real)

    row = record(tmp_path)
    row["rules"]["command"]["inputs"]["optional"] = [
        {"name": "runner_bin", "flag": "--runner-bin", "type": "path"},
    ]
    policy_path = __import__("pathlib").Path(row["catalog_path"]).parent / "runtime-policy.json"
    policy_path.write_text(json.dumps({
        "schema": "mcc-scenario-input-defaults-v1",
        "values": {"runner_bin": str(linked)},
    }), encoding="utf-8")
    policy_ref = {"path": policy_path.name, "sha256": hashlib.sha256(policy_path.read_bytes()).hexdigest(),
                  "size": policy_path.stat().st_size}
    catalog = __import__("pathlib").Path(row["catalog_path"])
    catalog.write_text(json.dumps({"files": [policy_ref], "publication": {"input_defaults": policy_ref}}))
    row["catalog_sha256"] = hashlib.sha256(catalog.read_bytes()).hexdigest()

    result = collect_operation_support(cfg, native=[], scenarios=[row])
    assert result["errors"] == [], result
    assert result["operations"][0]["context"]["input_defaults"] == {"runner_bin": str(real)}


def test_non_executable_path_default_is_rejected(tmp_path, monkeypatch):
    import hashlib
    import json
    from test_scenario_generic_execution import _bundle

    cfg, directory, _root, _count, _job = _bundle(tmp_path, monkeypatch)
    not_executable = tmp_path / "not-executable"
    not_executable.write_text("data\n", encoding="utf-8")
    row = record(tmp_path)
    row["rules"]["command"]["inputs"]["optional"] = [
        {"name": "runner_bin", "flag": "--runner-bin", "type": "path"},
    ]
    policy_path = __import__("pathlib").Path(row["catalog_path"]).parent / "runtime-policy.json"
    policy_path.write_text(json.dumps({
        "schema": "mcc-scenario-input-defaults-v1",
        "values": {"runner_bin": str(not_executable)},
    }), encoding="utf-8")
    policy_ref = {"path": policy_path.name, "sha256": hashlib.sha256(policy_path.read_bytes()).hexdigest(),
                  "size": policy_path.stat().st_size}
    catalog = __import__("pathlib").Path(row["catalog_path"])
    catalog.write_text(json.dumps({"files": [policy_ref], "publication": {"input_defaults": policy_ref}}))
    row["catalog_sha256"] = hashlib.sha256(catalog.read_bytes()).hexdigest()

    result = collect_operation_support(cfg, native=[], scenarios=[row])
    assert result["operations"] == []
    assert result["errors"] == ["operation_support_scenario_handler_invalid"]


def test_package_defaults_cannot_override_instance_or_job_identity(tmp_path):
    import hashlib
    import json
    row = record(tmp_path)
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"schema": "mcc-scenario-input-defaults-v1", "values": {"domain": "neighbor.example.invalid"}}))
    reference = {"path": policy.name, "sha256": hashlib.sha256(policy.read_bytes()).hexdigest(), "size": policy.stat().st_size}
    catalog = __import__("pathlib").Path(row["catalog_path"])
    catalog.write_text(json.dumps({"files": [reference], "publication": {"input_defaults": reference}}))
    row["catalog_sha256"] = hashlib.sha256(catalog.read_bytes()).hexdigest()
    result = collect_operation_support(None, native=[], scenarios=[row])
    assert result["operations"] == [] and result["errors"] == ["operation_support_scenario_handler_invalid"]


def test_scoped_cli_returns_bounded_failure_for_invalid_config(tmp_path, monkeypatch, capsys):
    import sys
    import json
    from mcd_agent import cli
    config = tmp_path / "broken.toml"
    config.write_text('broken = "private-secret-value')
    monkeypatch.setattr(sys, "argv", ["mcd-cli", "operation-support", "--config", str(config), "--instance-uid", "selected", "--json"])
    assert cli.main() == 1
    output = capsys.readouterr().out
    assert "private-secret-value" not in output
    report = json.loads(output)
    assert report["scope"] == "instance" and report["instance"] is None
    assert report["operations"] == [] and report["errors"] == ["operation_support_config_unavailable"]


def test_shared_native_operations_are_real_handlers_with_uid_bound_parseable_argv(tmp_path, monkeypatch):
    from mcd_agent import mautic_version_cache
    from mcd_agent.cli import _build_parser
    monkeypatch.setattr(mautic_version_cache, "read_mautic_version_evidence_read_only", lambda _: {"version": "7.2.3"})
    cfg, root = instance_fixture(tmp_path)
    report = collect_operation_support(cfg, instance_uid="selected")
    identifiers = {row["operation_id"] for row in report["operations"]}
    assert identifiers == {"mautic-console:" + key for key in ("segment_update", "campaign_update", "campaign_rebuild", "campaign_trigger", "import_run", "cache_clear", "cache_warmup")} | {"mautic-cache:hard", "mautic-permissions:fix", "mautic-admin:reset_password", "mautic-plugins:inventory", "mautic-plugins:enqueue", "mautic-patch:apply"}
    assert report["errors"] == []
    for row in report["operations"]:
        if row["operation_id"] == "mautic-plugins:inventory":
            assert row["binding"]["handler"] == "mcd_agent.plugins:run_plugins_interactive"
        if row["operation_id"] == "mautic-permissions:fix":
            assert row["binding"]["handler"] == "mcd_agent.cli:_run_permissions_fix"
        command = row["command"]
        argv = command["tokens"] + command["fixed_arguments"]
        for item in command["inputs"]["required"] + command["inputs"]["optional"]:
            value = "123" if item["name"] == "instance_id" else "install" if item["name"] == "action" else "fixture"
            argv += [item["flag"], value]
        args = _build_parser().parse_args(argv)
        assert getattr(args, "instance_uid", None) == "selected" or getattr(args, "root", None) == str(root)
    assert not list(tmp_path.glob("*secrets*"))
