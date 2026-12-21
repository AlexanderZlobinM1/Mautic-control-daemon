import base64
from copy import deepcopy
import hashlib
import json
from pathlib import Path

import pytest

from test_cached_mautic_context import populated
from test_mautic_patch_plan_v3 import MIGRATION, MigrationProvider, _plan
from mcd_agent.mautic_patch_operation import run
from mcd_agent.mautic_patch_public_catalog import (
    PublicPatchCatalogError, applicable, catalog_url, internal_plan, select_records, validate_catalog,
)


def document(records):
    raw = (json.dumps(records, sort_keys=True, ensure_ascii=True, separators=(",", ":")) + "\n").encode()
    return dict(schema="mcc-mautic-patch-catalog-v1", records=records,
        revision=hashlib.sha1(raw).hexdigest(), sha256=hashlib.sha256(raw).hexdigest())


def catalog_fixture():
    plan = _plan()
    row = deepcopy(plan["patches"][0])
    payload = plan["payloads"][0]
    row.update(status="active", enabled=True, install_types=["composer", "zip"],
        affected_ranges=[">=7.0.0 <7.3.0"], fixed_ranges=[], depends_on=[], conflicts_with=[],
        patch_path=row.pop("payload_path"), patch_sha256=payload["sha256"],
        payload=base64.b64decode(payload["content_base64"]).decode())
    return document([row])


def test_catalog_is_complete_canonical_document_not_projection():
    value = catalog_fixture()
    assert validate_catalog(value) == value
    changed = deepcopy(value)
    changed["records"][0]["enabled"] = False
    with pytest.raises(PublicPatchCatalogError, match="integrity_invalid"):
        validate_catalog(changed)
    changed = document(changed["records"])
    with pytest.raises(PublicPatchCatalogError, match="catalog_changed"):
        validate_catalog(changed, expected_sha256=value["sha256"])
    assert select_records(changed, version="7.2.3", install_type="composer") == []
    with pytest.raises(PublicPatchCatalogError, match="not_published"):
        select_records(changed, version="7.2.3", install_type="composer", patch_ids=[value["records"][0]["id"]])
    with pytest.raises(PublicPatchCatalogError, match="catalog_invalid"):
        validate_catalog(dict(schema="mcd-mautic-patch-catalog-projection-v1", selectors=[]))


def test_payload_and_compatibility_are_bound_even_with_recomputed_catalog_hash():
    value = catalog_fixture()
    row = value["records"][0]
    assert applicable(row, "7.2.4", "zip")
    assert not applicable(row, "7.3.0", "zip")
    row["payload"] += "corrupt"
    value = validate_catalog(document([row]))
    with pytest.raises(PublicPatchCatalogError, match="payload_integrity"):
        select_records(value, version="7.2.4", install_type="zip")
    # An unselected optional payload is not an execution prerequisite.
    assert select_records(value, version="4.4.0", install_type="zip") == []


def test_published_checkbox_versions_are_not_hidden_by_legacy_selectors():
    value = catalog_fixture()
    row = value["records"][0]
    row.update(affected_ranges=["=7.2.4"], fixed_ranges=["=7.2.4"], version_ranges=["=4.4.0"],
        mautic_lines=["4.4"], triggers=["daemon_reconcile"])
    selected = select_records(document([row]), version="7.2.4", install_type="composer",
        phase="before_plugin_reload", trigger="upgrade_lifecycle")
    assert [item["id"] for item in selected] == [row["id"]]
    assert not select_records(document([row]), version="7.2.3", install_type="composer")


def test_capability_variant_is_overlaid_only_for_internal_plan_and_preserves_base():
    value = catalog_fixture()
    base = value["records"][0]
    variant = deepcopy(base)
    variant["payload"] = variant["payload"].replace("after", "forward")
    variant["patch_sha256"] = hashlib.sha256(variant["payload"].encode()).hexdigest()
    variant["gate"] = deepcopy(base["gate"])
    variant["completed_state"] = {
        "schema": "mcd-mautic-patch-completed-state-v1",
        "source_files": [{"path": "docroot/app/fixture.txt", "sha256": ["0" * 64]}],
        "migrations": [],
        "predicates": [],
    }
    base["execution_variants"] = {
        "completed_forward_state_v1": {
            key: deepcopy(variant[key])
            for key in ("patch_path", "payload", "patch_sha256", "gate", "completed_state")
        }
    }
    value = document([base])
    original = deepcopy(value["records"][0])
    planned = internal_plan(value, select_records(value, version="7.2.3", install_type="composer"),
        source_version="7.2.3", target_version="7.2.3", install_type="composer",
        trigger="operator_action", phase="before_plugin_reload", operation="verify",
        run_id="variant-test", execution_context={
            "instance_uid": "fixture-instance",
            "application_root": "/var/www/fixture",
            "table_prefix": "",
        })
    assert planned["patches"][0]["completed_state"] == variant["completed_state"]
    assert planned["payloads"][0]["sha256"] == variant["patch_sha256"]
    assert value["records"][0] == original


def test_malformed_capability_variant_fails_closed():
    value = catalog_fixture()
    value["records"][0]["execution_variants"] = {
        "completed_forward_state_v1": {"patch_path": "fixtures/generic.patch"}
    }
    with pytest.raises(PublicPatchCatalogError, match="variant_fields_invalid"):
        internal_plan(value, select_records(value, version="7.2.3", install_type="composer"),
            source_version="7.2.3", target_version="7.2.3", install_type="composer",
            trigger="operator_action", phase="before_plugin_reload", operation="verify",
            run_id="variant-invalid")


def test_reference_only_apply_repeat_and_rollback_use_real_engine_and_cached_inventory(tmp_path, monkeypatch):
    config, installs = populated(tmp_path, monkeypatch)
    selected, neighbor = installs
    config.mcc_url = "https://example.invalid/api/v1"
    value = catalog_fixture()
    source = Path(selected.root) / "docroot/app/fixture.txt"
    source.parent.mkdir(parents=True)
    source.write_text("before\n")
    neighbor_file = Path(neighbor.root) / "unchanged"
    neighbor_file.write_text("neighbor")
    calls = []
    def fetch(url, token, **kwargs):
        calls.append((url, token))
        return value
    monkeypatch.setattr("mcd_agent.plugins._fetch_json", fetch)
    monkeypatch.setattr("mcd_agent.discovery.discover_mautic", lambda *a, **k: pytest.fail("operation rescanned"))
    options = dict(instance_uid=selected.instance_uid, run_id="reference-only-test",
        patch_ids=[value["records"][0]["id"]], reconcile=False)
    verified = run(config, operation="verify", **options)
    assert verified["status"] == "success", json.dumps(verified)
    assert source.read_text() == "before\n"
    applied = run(config, **options)
    assert applied["status"] == "success", applied
    assert source.read_text() == "after\n"
    assert applied["catalog_sha256"] == value["sha256"]
    repeated = run(config, **options)
    assert repeated["status"] == "success", repeated
    assert repeated["records"][0]["decision"] == "already"
    rolled_back = run(config, operation="rollback", **options)
    assert rolled_back["status"] == "success", rolled_back
    assert source.read_text() == "before\n"
    assert neighbor_file.read_text() == "neighbor"
    assert all(url == "https://example.invalid/api/v1/agent/mautic-patches/catalog" and token is None for url, token in calls)


def test_target_override_without_active_upgrade_is_rejected_before_fetch(tmp_path, monkeypatch):
    config, installs = populated(tmp_path, monkeypatch)
    monkeypatch.setattr("mcd_agent.mautic_patch_operation.fetch_catalog", lambda *a, **k: pytest.fail("unexpected fetch"))
    from mcd_agent.state_db import connect_state_db
    with connect_state_db(config.state_db_path) as connection:
        connection.execute("CREATE TABLE IF NOT EXISTS runtime_sync(key TEXT PRIMARY KEY,payload_json TEXT,updated_at REAL)")
    result = run(config, instance_uid=installs[0].instance_uid, run_id="not-an-upgrade",
        target_version="7.2.4", phase="post_source_install", catalog_sha256="0" * 64, reconcile=False)
    assert result["reason"] == "patch_target_not_bound_to_active_upgrade"


@pytest.mark.parametrize("problem, reason", [
    (None, None),
    ("missing-receipt", "patch_db_only_core_receipt_required"),
    ("foreign-receipt", "upgrade_core_receipt_binding_mismatch"),
    ("unpinned-source", "patch_db_only_source_not_fixed"),
])
def test_skeleton_db_only_admits_read_only_before_running_migration(tmp_path, monkeypatch, problem, reason):
    config, installs = populated(tmp_path, monkeypatch)
    install = installs[0]
    config.mcc_url = "https://example.invalid"
    root = Path(install.root)
    source = root / "docroot/app/fixture.txt"
    source.parent.mkdir(parents=True)
    source.write_text("before\n" if problem == "unpinned-source" else "after\n")
    source_before = source.stat()
    row = catalog_fixture()["records"][0]
    migration_path = "docroot/app/migrations/Version20261118090000.php"
    migration = root / migration_path
    migration.parent.mkdir()
    migration.write_text("<?php\n")
    phase = "post_source_install"
    row.update(phases=[phase], doctrine_migrations=[dict(fqcn=MIGRATION, source_path=migration_path,
        table_suffix="migrations", version_column="version", encoding="fqcn_utf8")])
    row["source_paths"].append(migration_path)
    catalog = document([row])
    monkeypatch.setattr("mcd_agent.plugins._fetch_json", lambda *a, **k: catalog)
    run_id = "skeleton-db-only"
    target = "7.2.4"
    active = dict(root=install.root, source_version="7.2.3", target_version=target)
    monkeypatch.setattr("mcd_agent.mautic_upgrade_runtime.active_context", lambda *a: active)
    monkeypatch.setattr("mcd_agent.mautic_upgrade_runtime.owns_admission", lambda *a: True)
    pins = dict(catalog_sha256=catalog["sha256"], composer_lock_sha256="b" * 64,
        manifest_sha256="c" * 64, file_set_sha256="d" * 64)
    prepared = dict(status="prepared", instance_uid=install.instance_uid, run_id=run_id,
        application_root=install.root, target_version=target, artifact={"sha256": "a" * 64}, **pins,
        patch_bindings={"deferred": [{"id": row["id"]}]}, deferred_database_plan={
            "schema": "mcd-mautic-upgrade-deferred-db-plan-v1", "target_version": target,
            "catalog_sha256": catalog["sha256"], "records": [{"id": row["id"]}],
            "phase_records": {phase: [row["id"]]},
        })
    monkeypatch.setattr("mcd_agent.upgrade_skeleton.bound_descriptor", lambda *a, **k: prepared)
    core = tmp_path / "core.json"
    core.write_text(json.dumps(dict(schema="mcd-mautic-upgrade-core-receipt-v1", status="success",
        instance_uid=install.instance_uid, run_id="foreign-run" if problem == "foreign-receipt" else run_id,
        application_root=install.root, source_version="7.2.3", target_version=target,
        artifact_sha256="sha256:" + "a" * 64, activation_receipt_sha256="sha256:" + "e" * 64,
        **{key: "sha256:" + value for key, value in pins.items()})))
    observations = []

    class ObservedProvider(MigrationProvider):
        def observe_declared_migrations(self, plan, operation, selected_phase):
            observations.append((operation, list(self.executed)))
            return super().observe_declared_migrations(plan, operation, selected_phase)

    provider = ObservedProvider()
    monkeypatch.setattr("mcd_agent.mautic_patch_fact_binding.bound_provider", lambda *a: provider)
    result = run(config, instance_uid=install.instance_uid, run_id=run_id, phase=phase,
        target_version=target, execution_mode="db_only", reconcile=False,
        core_receipt_path=None if problem == "missing-receipt" else str(core))
    assert source.stat().st_ino == source_before.st_ino
    assert source.read_text() == ("before\n" if problem == "unpinned-source" else "after\n")
    if reason:
        assert result["reason"] == reason, result
        assert provider.executed == []
        return
    assert result["status"] == "success", json.dumps(result)
    assert result["receipt_persistence"] == {"status": "saved"}
    assert result["records"][0]["migrations"][0]["after_state"] == "executed"
    assert observations == [("verify", []), ("apply", []), ("verify", [MIGRATION])]
    assert provider.executed == [MIGRATION]


@pytest.mark.parametrize("audit_write_fails", [False, True])
def test_ambiguous_source_failure_retains_scoped_terminal_evidence_without_reapplying(tmp_path, monkeypatch, audit_write_fails):
    config, installs = populated(tmp_path, monkeypatch)
    selected, neighbor = installs
    config.mcc_url = "https://example.invalid"
    value = catalog_fixture()
    source = Path(selected.root) / "docroot/app/fixture.txt"
    source.parent.mkdir(parents=True)
    source.write_text("unknown source state\n")
    neighbor_file = Path(neighbor.root) / "untouched"
    neighbor_file.write_text("neighbor")
    monkeypatch.setattr("mcd_agent.plugins._fetch_json", lambda *a, **k: value)
    if audit_write_fails:
        def fail(*args):
            raise OSError("private filesystem detail")
        monkeypatch.setattr("mcd_agent.mautic_patch_runtime._save_local_receipt", fail)
    phase = value["records"][0]["phases"][0]
    result = run(config, instance_uid=selected.instance_uid, run_id="failed-patch-audit",
        phase=phase, patch_ids=[value["records"][0]["id"]], reconcile=False)
    assert result["status"] == "error" and result["reason"] == "patch_source_state_ambiguous"
    assert result["selected"] == [value["records"][0]["id"]]
    assert result["records"][0]["decision"] == "error"
    assert source.read_text() == "unknown source state\n" and neighbor_file.read_text() == "neighbor"
    assert "private filesystem detail" not in json.dumps(result)
    if audit_write_fails:
        assert result["receipt_persistence"] == {"status": "failed", "reason": "OSError"}
    else:
        saved = json.loads(Path(result["receipt_path"]).read_text())
        assert saved["status"] == "error" and saved["reason"] == result["reason"]
        assert saved["instance_uid"] == selected.instance_uid and saved["run_id"] == "failed-patch-audit"
        assert saved["selected"] == result["selected"] and saved["phase"] == phase


def test_verify_failure_does_not_save_a_mutating_operation_receipt(tmp_path, monkeypatch):
    config, installs = populated(tmp_path, monkeypatch)
    config.mcc_url = "https://example.invalid"
    value = catalog_fixture()
    source = Path(installs[0].root) / "docroot/app/fixture.txt"
    source.parent.mkdir(parents=True)
    source.write_text("unknown\n")
    monkeypatch.setattr("mcd_agent.plugins._fetch_json", lambda *a, **k: value)
    monkeypatch.setattr("mcd_agent.mautic_patch_runtime._save_local_receipt", lambda *a: pytest.fail("verify wrote an operation receipt"))
    result = run(config, instance_uid=installs[0].instance_uid, run_id="verify-failure", operation="verify", reconcile=False)
    assert result["status"] == "error" and result["reason"] == "patch_source_state_ambiguous"
    assert "receipt_persistence" not in result


def test_fact_diagnostic_survives_facade_without_exposing_raw_rows(tmp_path, monkeypatch):
    from mcd_agent.mautic_patch_facts import migration_state, PatchFactsError
    config, installs = populated(tmp_path, monkeypatch)
    config.mcc_url = "https://example.invalid"
    value = catalog_fixture()
    monkeypatch.setattr("mcd_agent.plugins._fetch_json", lambda *a, **k: value)
    def fail(*a, **k):
        migration_state([None], "Mautic\\Migrations\\Version20211209022550")
    monkeypatch.setattr("mcd_agent.mautic_patch_operation.execute", fail)
    result = run(config, instance_uid=installs[0].instance_uid, run_id="fact-error", reconcile=False)
    assert result["reason"] == "fact_migration_encoding_unknown"
    assert result["diagnostic"]["category"] == "null"
    assert result["diagnostic"]["rows"] == 1
    assert "Version20211209022550" not in json.dumps(result)
    saved = json.loads(Path(result["receipt_path"]).read_bytes())
    assert saved["diagnostic"] == result["diagnostic"]


@pytest.mark.parametrize("raw", ["password=secret", '{"v":2,"secret":"password"}',
    '{"v":2,"category":"repo.invalid/private?token=secret"}', '[]'])
def test_fact_diagnostic_rejects_unknown_or_sensitive_fields(raw):
    from mcd_agent.mautic_patch_operation import _failure_diagnostic
    reason, diagnostic = _failure_diagnostic(ValueError("fact_migration_encoding_unknown;diagnostic=" + raw))
    assert reason == "fact_migration_encoding_unknown" and diagnostic is None
