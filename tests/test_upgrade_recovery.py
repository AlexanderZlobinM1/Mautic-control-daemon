from copy import deepcopy
import json
from pathlib import Path

import pytest

from test_upgrade_owned_admission import owned_fixture
from mcd_agent.mautic_upgrade_runtime import operation_key, resume_context
from mcd_agent.scenario_command_runtime import _resolve_target
from mcd_agent.state_db import connect_state_db


def failed_source_job(tmp_path, monkeypatch):
    config, installs, run, job = owned_fixture(tmp_path, monkeypatch)
    selected = installs[0]
    providers = {"source_version": "7.2.4", "install_type": "composer",
                 "project_root": selected.root, "application_root": selected.root,
                 "mautic_application_root": selected.root}
    result = {"status": "failed", "maintenance": {"admission_restored": True, "instance_uid": selected.instance_uid, "run_id": run},
        "terminal_receipt": {"schema": "mcd-self-hosted-terminal-receipt-v2", "status": "failed",
            "run_id": run, "instance_uid": selected.instance_uid,
            "failed_stage": "catalog_after_source", "error_code": "mcd_domain_operation_failed",
            "steps": [{"id": "composer_update", "result": {"exit_code": 0,
                "backup": {"directory": str(Path(selected.root) / ".mcd/upgrade" / run)}}}]}}
    assert job(lambda: result) == result
    directory = Path(selected.root) / ".mcd/patch-plan-v3"
    directory.mkdir(parents=True)
    (directory / (run + ".post_source_install.evidence.json")).write_text(json.dumps({
        "schema": "mcd-mautic-patch-operation-v1", "status": "error", "operation": "apply",
        "phase": "post_source_install", "run_id": run, "instance_uid": selected.instance_uid,
        "target_version": "7.2.4", "selected": ["TARGET-PATCH"], "records": []}))
    return config, selected.instance_uid, run, providers


def test_only_verified_completion_selects_installed_target_without_replaying_previous(tmp_path, monkeypatch):
    config, uid, old_run, providers = failed_source_job(tmp_path, monkeypatch)
    with connect_state_db(config.state_db_path) as conn:
        before = conn.execute("SELECT payload_json FROM runtime_sync WHERE key=?", (operation_key(old_run),)).fetchone()[0]
    resumed = resume_context(config, uid, old_run, providers, "7.2.4")
    assert resumed == {"resume_from_run": old_run, "resume_after_stage": "composer_update", "target_version": "7.2.4"}
    manifest = {"targets": [{"source_line": "7.2", "target_version": "7.2.4", "install_types": ["composer"]}]}
    assert _resolve_target(manifest, {}, "7.2.4", "composer", "7.2.4") is None
    assert _resolve_target(manifest, {}, "7.2.4", "composer", "7.2.4", allow_current=True) == "7.2.4"
    assert _resolve_target(manifest, {}, "7.2.5", "composer", "7.2.4", allow_current=True) is None
    with connect_state_db(config.state_db_path) as conn:
        assert conn.execute("SELECT payload_json FROM runtime_sync WHERE key=?", (operation_key(old_run),)).fetchone()[0] == before
        assert json.loads(before)["upgrade_context"]["target_version"] == "7.2.4"


@pytest.mark.parametrize("change", ["uid", "root", "target", "source", "zip", "active", "success",
    "later_stage", "source_error", "not_restored", "missing_step", "malformed_step", "foreign_backup"])
def test_completion_rejects_foreign_partial_or_unproven_operation(tmp_path, monkeypatch, change):
    config, uid, old_run, providers = failed_source_job(tmp_path, monkeypatch)
    target = "7.2.4"
    with connect_state_db(config.state_db_path) as conn:
        old = json.loads(conn.execute("SELECT payload_json FROM runtime_sync WHERE key=?", (operation_key(old_run),)).fetchone()[0])
        terminal = old["result"]["terminal_receipt"]
        if change == "uid": uid = "foreign.invalid"
        if change == "root": providers["project_root"] += "-foreign"
        if change == "target": target = "7.2.5"
        if change == "source": providers["source_version"] = "7.2.3"
        if change == "zip": providers["install_type"] = "zip"
        if change == "active": old["phase"] = "started"
        if change == "success": old["result"]["status"] = "succeeded"
        if change == "later_stage": terminal["failed_stage"] = "doctrine_migrations"
        if change == "source_error": terminal["steps"][0]["result"]["exit_code"] = 100
        if change == "not_restored": old["result"]["maintenance"]["admission_restored"] = False
        if change == "missing_step": terminal["steps"] = []
        if change == "malformed_step": terminal["steps"] = ["invalid"]
        if change == "foreign_backup": terminal["steps"][0]["result"]["backup"]["directory"] += "-foreign"
        conn.execute("UPDATE runtime_sync SET payload_json=? WHERE key=?", (json.dumps(old), operation_key(old_run)))
    with pytest.raises(ValueError, match="upgrade_resume_"):
        resume_context(config, uid, old_run, providers, target)


def test_completion_supports_existing_source_receipt_without_new_journal_metadata(tmp_path, monkeypatch):
    config, uid, old_run, providers = failed_source_job(tmp_path, monkeypatch)
    with connect_state_db(config.state_db_path) as conn:
        old = json.loads(conn.execute("SELECT payload_json FROM runtime_sync WHERE key=?", (operation_key(old_run),)).fetchone()[0])
        old.pop("upgrade_context")
        conn.execute("UPDATE runtime_sync SET payload_json=? WHERE key=?", (json.dumps(old), operation_key(old_run)))
    assert resume_context(config, uid, old_run, providers, "7.2.4")["resume_after_stage"] == "composer_update"


@pytest.mark.parametrize("change", ["target", "uid", "outcome", "missing", "symlink", "engine_intent"])
def test_completion_requires_exact_prewrite_phase_receipt(tmp_path, monkeypatch, change):
    import hashlib
    config, uid, run, providers = failed_source_job(tmp_path, monkeypatch)
    directory = Path(providers["application_root"]) / ".mcd/patch-plan-v3"
    path = directory / (run + ".post_source_install.evidence.json")
    phase = json.loads(path.read_bytes())
    if change == "target": phase["target_version"] = "7.2.5"
    if change == "uid": phase["instance_uid"] = "foreign.invalid"
    if change == "outcome": phase["records"] = [{"id": "TARGET-PATCH", "decision": "applied"}]
    path.write_text(json.dumps(phase))
    if change == "missing": path.unlink()
    if change == "symlink":
        actual = directory / "actual.json"
        path.rename(actual); path.symlink_to(actual)
    if change == "engine_intent":
        engine = hashlib.sha256(json.dumps([run, "post_source_install", phase["selected"]], separators=(",", ":")).encode()).hexdigest()
        (directory / (engine + ".post_source_install.json")).write_text('{}')
    with pytest.raises(ValueError, match="upgrade_resume_"):
        resume_context(config, uid, run, providers, "7.2.4")


def test_composer_project_admission_and_application_phase_journal_are_distinct(tmp_path, monkeypatch):
    config, uid, run, providers = failed_source_job(tmp_path, monkeypatch)
    project = Path(providers["project_root"])
    old = project / ".mcd/patch-plan-v3"
    app = project / "docroot"
    (app / ".mcd").mkdir(parents=True)
    old.rename(app / ".mcd/patch-plan-v3")
    providers["mautic_application_root"] = str(app)
    assert providers["application_root"] == str(project)  # admission identity
    assert not old.exists()
    assert resume_context(config, uid, run, providers, "7.2.4")["resume_after_stage"] == "composer_update"
