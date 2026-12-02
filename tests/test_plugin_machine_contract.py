from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import pytest

from mcd_agent import plugins


def _terminal_v1(operation_id: str) -> dict[str, object]:
    return {
        "schema": "mcd-plugin-apply-result-v1",
        "operation": "plugin_apply",
        "operation_id": operation_id,
        "root": "/srv/tenant-one",
        "action": "auto",
        "event": "completed",
        "terminal": True,
        "selected": [{
            "plugin_uid": "vendor.demo:7",
            "package_uid": "vendor.demo.standard:7",
            "bundle": "VendorDemoBundle",
            "install_bundle": "VendorDemoBundle",
            "expected_version": "1.2.3",
        }],
        "files_applied": True,
        "post_step_status": "success",
        "cache_inventory_confirmed": True,
        "overall_status": "success",
        "rc": 0,
        "inventory": [{"bundle": "VendorDemoBundle", "installed_version": "1.2.3"}],
        "error": "",
        "catalog_sha256": "c" * 64,
    }


def _read_machine_result(capsys: pytest.CaptureFixture[str]) -> tuple[str, dict[str, object]]:
    output = capsys.readouterr().out
    lines = output.splitlines()
    assert len(lines) == 1
    prefix = "MCD_PLUGIN_OPERATION_RESULT="
    assert lines[0].startswith(prefix)
    return output, json.loads(lines[0][len(prefix):])


def test_machine_contract_emits_one_terminal_host_independent_result(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(
        plugins,
        "_select_install_with_db",
        lambda _config, selector: SimpleNamespace(instance_uid=selector, root="/srv/tenant-one"),
    )

    def run(**kwargs):
        calls.append(kwargs)
        print("human progress containing /srv/tenant-one and host-a")
        print("MCD_PLUGIN_APPLY_RESULT=" + json.dumps(_terminal_v1(kwargs["operation_id"])))
        return 0

    monkeypatch.setattr(plugins, "run_plugins_interactive", run)

    rc = plugins.run_plugins_machine(
        config=SimpleNamespace(),
        instance_uid="tenant-one",
        plugin_uids=["vendor.demo:7"],
        action="auto",
        operation_id="mcc-op-123",
    )

    output, result = _read_machine_result(capsys)
    assert rc == 0
    assert result["schema"] == "mcd-plugin-operation-result-v2"
    assert result["operation_id"] == "mcc-op-123"
    assert result["instance_uid"] == "tenant-one"
    assert result["plugin_uids"] == ["vendor.demo:7"]
    assert result["package_uids"] == []
    assert result["status"] == "success"
    assert result["files_applied"] is True
    assert result["filesystem_changed"] is True
    assert result["post_step_status"] == "success"
    assert result["execution_state"] == "confirmed_success"
    assert result["partial_state"] is False
    assert result["rollback_status"] == "not_required"
    assert result["manual_recovery_required"] is False
    assert result["state_confirmation_required"] is False
    assert result["automatic_replay_allowed"] is False
    assert result["catalog_sha256"] == "c" * 64
    assert result["terminal"] is True
    assert "/srv/tenant-one" not in output
    assert "host-a" not in output
    assert "root" not in result
    assert "host" not in result
    assert calls[0]["root"] == "tenant-one"
    assert calls[0]["operation_id"] == "mcc-op-123"

    receipt_sha = result.pop("receipt_sha256")
    canonical = json.dumps(result, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    assert receipt_sha == hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def test_machine_contract_resolves_public_domain_to_local_uid(monkeypatch, capsys):
    local_uid = "12abe974-a8cc-43e8-b57b-25a8ec746f3f"
    monkeypatch.setattr(
        plugins,
        "_select_install_with_db",
        lambda _config, _selector: SimpleNamespace(instance_uid=local_uid, root="/srv/tenant-one"),
    )

    def run(**kwargs):
        assert kwargs["root"] == local_uid
        print("MCD_PLUGIN_APPLY_RESULT=" + json.dumps(_terminal_v1(kwargs["operation_id"])))
        return 0

    monkeypatch.setattr(plugins, "run_plugins_interactive", run)
    rc = plugins.run_plugins_machine(
        config=SimpleNamespace(),
        instance_uid="hopcroftpropertyexperts.sales-snap.com@old-host",
        plugin_uids=["vendor.demo:7"],
        action="auto",
        operation_id="mcc-op-domain",
    )

    _output, result = _read_machine_result(capsys)
    assert rc == 0
    assert result["instance_uid"] == local_uid
    assert result["status"] == "success"


def test_machine_auto_result_reports_exact_package_skipped_by_policy(monkeypatch, capsys):
    monkeypatch.setattr(
        plugins,
        "_select_install_with_db",
        lambda _config, selector: SimpleNamespace(instance_uid=selector, root="/srv/tenant-one"),
    )

    def run(**kwargs):
        terminal = _terminal_v1(kwargs["operation_id"])
        terminal["selected"] = []
        terminal["inventory"] = []
        terminal["files_applied"] = False
        terminal["post_step_status"] = "skipped_by_policy"
        print("MCD_PLUGIN_APPLY_RESULT=" + json.dumps(terminal))
        return 0

    monkeypatch.setattr(plugins, "run_plugins_interactive", run)
    rc = plugins.run_plugins_machine(
        config=SimpleNamespace(),
        instance_uid="tenant-one",
        plugin_uids=["vendor.demo:7"],
        package_uids=["vendor.demo.standard:7"],
        action="auto",
        operation_id="mcc-op-policy-123",
    )

    _output, result = _read_machine_result(capsys)
    assert rc == 0
    assert result["status"] == "success"
    assert result["policy_skipped_package_uids"] == ["vendor.demo.standard:7"]
    assert result["selected"] == []


@pytest.mark.parametrize(
    ("instance_uid", "legacy_root", "error_code"),
    [
        ("tenant-one", "/srv/tenant-one", "plugin_machine_root_forbidden"),
    ],
)
def test_machine_contract_rejects_root_identity(
    monkeypatch,
    capsys,
    instance_uid,
    legacy_root,
    error_code,
):
    monkeypatch.setattr(
        plugins,
        "run_plugins_interactive",
        lambda **_kwargs: pytest.fail("plugin transaction must not start"),
    )

    rc = plugins.run_plugins_machine(
        config=SimpleNamespace(),
        instance_uid=instance_uid,
        plugin_uids=["vendor.demo:7"],
        action="auto",
        operation_id="mcc-op-123",
        legacy_root=legacy_root,
    )

    output, result = _read_machine_result(capsys)
    assert rc == 1
    assert result["status"] == "failed"
    assert result["error_code"] == error_code
    assert result["instance_uid"] == "tenant-one"
    assert "@host-a" not in output
    assert "/srv/tenant-one" not in output


def test_local_selector_accepts_uid_domain_and_legacy_host_suffix(monkeypatch):
    install = SimpleNamespace(
        instance_uid="12abe974-a8cc-43e8-b57b-25a8ec746f3f",
        root="/srv/tenant-one",
        name="tenant-one.example",
        primary_domain="tenant-one.example",
        domains=["tenant-one.example", "www.tenant-one.example"],
    )
    monkeypatch.setattr(plugins, "discover_mautic", lambda *_args, **_kwargs: [install])
    monkeypatch.setattr(
        plugins,
        "resolve_agent_identity",
        lambda _config: {"effective_mcc_host_name": "host-a"},
    )
    config = SimpleNamespace(
        discovery_roots=[],
        exclude_path_contains=[],
        supported_mautic_majors=[7],
        custom_instances=[],
    )

    assert plugins._select_install_with_db(config, install.instance_uid) is install
    assert plugins._select_install_with_db(config, "tenant-one.example") is install
    assert plugins._select_install_with_db(config, "www.tenant-one.example@retired-host") is install
    with pytest.raises(RuntimeError, match="not found"):
        plugins._select_install_with_db(config, "other.example@host-a")


def test_plugin_apply_selection_carries_stable_uid():
    selected = [{
        "plugin_uid": "vendor.demo:7",
        "package_uid": "vendor.demo.standard:7",
        "bundle": "VendorDemoBundle",
        "install_bundle": "VendorDemoBundle",
        "item": {"version": "1.2.3"},
    }]
    assert plugins._plugin_apply_selection(selected) == [{
        "plugin_uid": "vendor.demo:7",
        "package_uid": "vendor.demo.standard:7",
        "bundle": "VendorDemoBundle",
        "install_bundle": "VendorDemoBundle",
        "expected_version": "1.2.3",
    }]


def test_package_uid_selects_exactly_one_variant_and_plugin_uid_alone_is_ambiguous():
    rows = [
        {
            "selectable": True,
            "plugin_uid": "hostnet.auth:6-7",
            "package_uid": "hostnet.auth.standard:6-7",
            "bundle": "HostnetAuthBundle",
        },
        {
            "selectable": True,
            "plugin_uid": "hostnet.auth:6-7",
            "package_uid": "hostnet.auth.managed:6-7",
            "bundle": "HostnetAuthManagedBundle",
        },
    ]

    with pytest.raises(RuntimeError, match="plugin uid is ambiguous"):
        plugins._select_plugin_rows_by_identity(
            rows,
            plugin_uids=["hostnet.auth:6-7"],
            package_uids=[],
        )

    selected = plugins._select_plugin_rows_by_identity(
        rows,
        plugin_uids=["hostnet.auth:6-7"],
        package_uids=["hostnet.auth.managed:6-7"],
    )
    assert [row["bundle"] for row in selected] == ["HostnetAuthManagedBundle"]


def test_package_uid_must_belong_to_requested_logical_plugin():
    rows = [{
        "selectable": True,
        "plugin_uid": "vendor.other:7",
        "package_uid": "vendor.other.standard:7",
        "bundle": "VendorOtherBundle",
    }]

    with pytest.raises(RuntimeError, match="do not belong"):
        plugins._select_plugin_rows_by_identity(
            rows,
            plugin_uids=["vendor.demo:7"],
            package_uids=["vendor.other.standard:7"],
        )


def test_one_logical_plugin_cannot_select_two_package_variants():
    rows = [
        {
            "selectable": True,
            "plugin_uid": "hostnet.auth:6-7",
            "package_uid": "hostnet.auth.standard:6-7",
        },
        {
            "selectable": True,
            "plugin_uid": "hostnet.auth:6-7",
            "package_uid": "hostnet.auth.managed:6-7",
        },
    ]

    with pytest.raises(RuntimeError, match="exactly one package projection"):
        plugins._select_plugin_rows_by_identity(
            rows,
            plugin_uids=["hostnet.auth:6-7"],
            package_uids=["hostnet.auth.standard:6-7", "hostnet.auth.managed:6-7"],
        )


def test_multiple_logical_plugins_select_every_exact_projection():
    rows = [
        {
            "selectable": True,
            "plugin_uid": "vendor.runtime:7",
            "package_uid": "vendor.runtime.managed:7",
            "bundle": "VendorRuntimeManagedBundle",
        },
        {
            "selectable": True,
            "plugin_uid": "vendor.dependency-one:7",
            "package_uid": "vendor.dependency-one.standard:7",
            "bundle": "VendorDependencyOneBundle",
        },
        {
            "selectable": True,
            "plugin_uid": "vendor.dependency-two:7",
            "package_uid": "vendor.dependency-two.standard:7",
            "bundle": "VendorDependencyTwoBundle",
        },
    ]

    selected = plugins._select_plugin_rows_by_identity(
        rows,
        plugin_uids=[
            "vendor.runtime:7",
            "vendor.dependency-one:7",
            "vendor.dependency-two:7",
        ],
        package_uids=[
            "vendor.runtime.managed:7",
            "vendor.dependency-one.standard:7",
            "vendor.dependency-two.standard:7",
        ],
    )

    assert {row["bundle"] for row in selected} == {
        "VendorRuntimeManagedBundle",
        "VendorDependencyOneBundle",
        "VendorDependencyTwoBundle",
    }


def test_companion_projection_is_not_treated_as_runtime_competitor():
    selected = [
        {
            "bundle": "AmazonSesUpstreamBundle",
            "install_bundle": "AmazonSesBundle",
            "item": {
                "bundle": "AmazonSesUpstreamBundle",
                "replaces": ["AmazonSesManagedBundle"],
            },
        },
        {
            "bundle": "AmazonSnsCallbackBundle",
            "install_bundle": "AmazonSnsCallbackBundle",
            "item": {
                "bundle": "AmazonSnsCallbackBundle",
                "replaces": ["MauticAmazonSesBundle"],
            },
        },
    ]

    plugins._validate_selected_exclusive_conflicts(selected, context={"installed_plugins": {}})


def test_machine_contract_passes_package_projection_and_binds_it_to_receipt(monkeypatch, capsys):
    monkeypatch.setattr(
        plugins,
        "_select_install_with_db",
        lambda _config, selector: SimpleNamespace(instance_uid=selector, root="/srv/tenant-one"),
    )
    calls = []

    def run(**kwargs):
        calls.append(kwargs)
        print("MCD_PLUGIN_APPLY_RESULT=" + json.dumps(_terminal_v1(kwargs["operation_id"])))
        return 0

    monkeypatch.setattr(plugins, "run_plugins_interactive", run)
    assert plugins.run_plugins_machine(
        config=SimpleNamespace(),
        instance_uid="tenant-one",
        plugin_uids=["vendor.demo:7"],
        package_uids=["vendor.demo.standard:7"],
        action="install",
        operation_id="mcc-op-package",
    ) == 0

    _, result = _read_machine_result(capsys)
    assert calls[0]["plugin_uids"] == ["vendor.demo:7"]
    assert calls[0]["package_uids"] == ["vendor.demo.standard:7"]
    assert result["package_uids"] == ["vendor.demo.standard:7"]


def test_plugin_filesystem_closure_fails_before_transaction(monkeypatch):
    monkeypatch.setattr(
        plugins,
        "plugin_filesystem_component_preflight",
        lambda _config, refresh=True: {
            "status": "unavailable",
            "reason": "plugin_filesystem_bindings_missing",
            "operations": [{"operation": "manifest-owned-operation"}],
            "capabilities": [],
        },
    )

    with pytest.raises(RuntimeError, match="plugin_filesystem_bindings_missing"):
        plugins._require_plugin_filesystem_bindings(SimpleNamespace())


def test_machine_contract_same_operation_replays_deterministic_terminal_receipt(monkeypatch, capsys):
    monkeypatch.setattr(
        plugins,
        "_select_install_with_db",
        lambda _config, selector: SimpleNamespace(instance_uid=selector, root="/srv/tenant-one"),
    )

    def run(**kwargs):
        print("MCD_PLUGIN_APPLY_RESULT=" + json.dumps(_terminal_v1(kwargs["operation_id"])))
        return 0

    monkeypatch.setattr(plugins, "run_plugins_interactive", run)
    arguments = {
        "config": SimpleNamespace(),
        "instance_uid": "tenant-one",
        "plugin_uids": ["vendor.demo:7"],
        "action": "auto",
        "operation_id": "mcc-op-replay",
    }

    assert plugins.run_plugins_machine(**arguments) == 0
    _, first = _read_machine_result(capsys)
    assert plugins.run_plugins_machine(**arguments) == 0
    _, second = _read_machine_result(capsys)
    assert first == second


def test_machine_contract_preserves_terminal_failure_evidence(monkeypatch, capsys):
    monkeypatch.setattr(
        plugins,
        "_select_install_with_db",
        lambda _config, selector: SimpleNamespace(instance_uid=selector, root="/srv/tenant-one"),
    )

    def run(**kwargs):
        terminal = _terminal_v1(kwargs["operation_id"])
        terminal.update({
            "overall_status": "failed",
            "post_step_status": "failed",
            "cache_inventory_confirmed": False,
            "rc": 7,
            "inventory": [],
            "error": "native_plugin_registration_failed",
        })
        print("MCD_PLUGIN_APPLY_RESULT=" + json.dumps(terminal))
        raise RuntimeError("native_plugin_registration_failed")

    monkeypatch.setattr(plugins, "run_plugins_interactive", run)

    rc = plugins.run_plugins_machine(
        config=SimpleNamespace(),
        instance_uid="tenant-one",
        plugin_uids=["vendor.demo:7"],
        action="auto",
        operation_id="mcc-op-failed",
    )

    _, result = _read_machine_result(capsys)
    assert rc == 1
    assert result["status"] == "failed"
    assert result["terminal"] is True
    assert result["rc"] == 7
    assert result["error_code"] == "plugin_operation_failed"
    assert result["error"] == "native_plugin_registration_failed"
    assert result["selected"][0]["plugin_uid"] == "vendor.demo:7"
    assert result["inventory"] == []
    assert result["files_applied"] is True
    assert result["post_step_status"] == "failed"
    assert result["cache_inventory_confirmed"] is False
    assert result["execution_state"] == "partial_failure"
    assert result["partial_state"] is True
    assert result["rollback_status"] == "not_attempted"
    assert result["manual_recovery_required"] is True
    assert result["state_confirmation_required"] is True
    assert result["automatic_replay_allowed"] is False


def test_machine_contract_marks_validation_failure_as_preflight_no_write(monkeypatch, capsys):
    monkeypatch.setattr(
        plugins,
        "run_plugins_interactive",
        lambda **_kwargs: pytest.fail("preflight rejection must not start plugin transaction"),
    )

    rc = plugins.run_plugins_machine(
        config=SimpleNamespace(),
        instance_uid="tenant-one@",
        plugin_uids=["vendor.demo:7"],
        action="auto",
        operation_id="mcc-op-preflight",
    )

    _, result = _read_machine_result(capsys)
    assert rc == 1
    assert result["execution_state"] == "preflight_no_write"
    assert result["files_applied"] is False
    assert result["filesystem_changed"] is False
    assert result["post_step_status"] == "not_started"
    assert result["partial_state"] is False
    assert result["rollback_status"] == "not_required"
    assert result["manual_recovery_required"] is False
    assert result["state_confirmation_required"] is False


def test_machine_contract_marks_missing_terminal_failure_state_unknown(monkeypatch, capsys):
    monkeypatch.setattr(
        plugins,
        "_select_install_with_db",
        lambda _config, selector: SimpleNamespace(instance_uid=selector, root="/srv/tenant-one"),
    )
    monkeypatch.setattr(
        plugins,
        "run_plugins_interactive",
        lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("engine_failed_without_terminal")),
    )

    rc = plugins.run_plugins_machine(
        config=SimpleNamespace(),
        instance_uid="tenant-one",
        plugin_uids=["vendor.demo:7"],
        action="auto",
        operation_id="mcc-op-unknown",
    )

    _, result = _read_machine_result(capsys)
    assert rc == 1
    assert result["execution_state"] == "failure_state_unknown"
    assert result["files_applied"] is None
    assert result["filesystem_changed"] is None
    assert result["partial_state"] is None
    assert result["rollback_status"] == "unknown"
    assert result["manual_recovery_required"] is True
    assert result["state_confirmation_required"] is True


def test_machine_contract_marks_contradictory_success_terminal_unknown(monkeypatch, capsys):
    monkeypatch.setattr(
        plugins,
        "_select_install_with_db",
        lambda _config, selector: SimpleNamespace(instance_uid=selector, root="/srv/tenant-one"),
    )

    def run(**kwargs):
        print("MCD_PLUGIN_APPLY_RESULT=" + json.dumps(_terminal_v1(kwargs["operation_id"])))
        return 9

    monkeypatch.setattr(plugins, "run_plugins_interactive", run)
    rc = plugins.run_plugins_machine(
        config=SimpleNamespace(),
        instance_uid="tenant-one",
        plugin_uids=["vendor.demo:7"],
        action="auto",
        operation_id="mcc-op-contradictory",
    )

    _, result = _read_machine_result(capsys)
    assert rc == 1
    assert result["execution_state"] == "failure_state_unknown"
    assert result["files_applied"] is True
    assert result["partial_state"] is None
    assert result["rollback_status"] == "unknown"
    assert result["manual_recovery_required"] is True


def test_machine_contract_remove_reports_filesystem_change(monkeypatch, capsys):
    monkeypatch.setattr(
        plugins,
        "_select_install_with_db",
        lambda _config, selector: SimpleNamespace(instance_uid=selector, root="/srv/tenant-one"),
    )

    def run(**kwargs):
        terminal = _terminal_v1(kwargs["operation_id"])
        terminal["action"] = "remove"
        print("MCD_PLUGIN_APPLY_RESULT=" + json.dumps(terminal))
        return 0

    monkeypatch.setattr(plugins, "run_plugins_interactive", run)
    rc = plugins.run_plugins_machine(
        config=SimpleNamespace(),
        instance_uid="tenant-one",
        plugin_uids=["vendor.demo:7"],
        action="remove",
        operation_id="mcc-op-remove",
    )

    _, result = _read_machine_result(capsys)
    assert rc == 0
    assert result["action"] == "remove"
    assert result["files_applied"] is True
    assert result["filesystem_changed"] is True
    assert result["execution_state"] == "confirmed_success"
