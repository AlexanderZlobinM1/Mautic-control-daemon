from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from mcd_agent import mautic_patch_plan_v3 as executor


FIXTURE = Path(__file__).parents[1] / "mcd_agent" / "contracts" / "fixtures" / "mautic-patch-resolution-v1.json"


def _plan():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))["resolve_response"]["plan"]


def _payload(plan, content: bytes) -> None:
    item = plan["payloads"][0]
    item["content_base64"] = base64.b64encode(content).decode("ascii")
    item["sha256"] = hashlib.sha256(content).hexdigest()


MIGRATION = "Mautic\\Migrations\\Version20261118090000"


class MigrationProvider:
    def __init__(self, state="pending", fail_once=False):
        self.states = {MIGRATION: state, "Mautic\\Migrations\\Version20200101000000": "pending"}
        self.executed = []
        self.fail_once = fail_once

    def __call__(self, *_args, **_kwargs):
        raise AssertionError("ordinary predicate provider must not run for declaration-only plans")

    def observe_declared_migrations(self, plan, _operation, phase):
        records = {}
        for record in plan["patches"]:
            if phase in record["phases"] and record.get("doctrine_migrations"):
                records[record["id"]] = [
                    {"fqcn": item["fqcn"], "state": self.states[item["fqcn"]]}
                    for item in record["doctrine_migrations"]
                ]
        return {"schema": "mcd-mautic-patch-migrations-observation-v1", "records": records,
                "observations_sha256": "0" * 64}

    def execute_declared_migration(self, declaration):
        self.executed.append(declaration["fqcn"])
        if self.fail_once:
            self.fail_once = False
            return 1
        self.states[declaration["fqcn"]] = "executed"
        return 0


class CompletedStateProvider(MigrationProvider):
    def __init__(self, plan, matched=True):
        super().__init__(state="executed")
        self.plan = plan
        self.matched = matched

    def __call__(self, plan, _operation, _phase):
        binding = {
            "schema": "mcd-mautic-patch-facts-admission-v1",
            "plan_sha256": "0" * 64,
            "completed_states": {},
        }
        record = plan["patches"][0]
        state = {
            "schema": "mcd-mautic-patch-completed-state-observation-v1",
            "source_files": [],
            "observation": {"schema": "mcd-mautic-patch-facts-v1", "facts": []},
            "matched": self.matched,
        }
        state["observations_sha256"] = "0" * 64
        binding["completed_states"] = {record["id"]: state}
        return {"schema": "mcd-mautic-patch-facts-admission-v1",
                "observation_binding": binding,
                "observations_sha256": executor.canonical_json_sha256(binding),
                "records": {record["id"]: {"preconditions": True, "rollback_preconditions": True}},
                "completed_states": binding["completed_states"],
                "invocation": {"operation": "apply", "phase": plan["phase"]},
                "invocation_sha256": "0" * 64}


class MauticPatchPlanV3Tests(unittest.TestCase):
    def migration_plan(self, *, run_id="fixture-run"):
        plan = _plan()
        plan["run_id"] = run_id
        plan["execution_context"] = {
            "instance_uid": "fixture-instance",
            "application_root": str(self.root),
            "table_prefix": "",
        }
        migration_path = "docroot/app/migrations/Version20261118090000.php"
        migration_file = self.root / migration_path
        migration_file.parent.mkdir(parents=True, exist_ok=True)
        migration_file.write_text("<?php final class Version20261118090000 {}\n", encoding="utf-8")
        record = plan["patches"][0]
        record["source_paths"].append(migration_path)
        record["doctrine_migrations"] = [{
            "fqcn": MIGRATION,
            "source_path": migration_path,
            "table_suffix": "migrations",
            "version_column": "version",
            "encoding": "fqcn_utf8",
        }]
        return plan

    def test_declared_migration_runs_after_source_and_receipt_is_bounded(self):
        plan = self.migration_plan()
        provider = MigrationProvider()
        result = executor.execute(str(self.root), plan, facts_provider=provider)
        self.assertEqual(self.source.read_bytes(), b"after\n")
        self.assertEqual(provider.executed, [MIGRATION])
        migration = result["patches"][0]["migrations"][0]
        self.assertEqual(
            migration,
            {"fqcn": MIGRATION, "source_path": "docroot/app/migrations/Version20261118090000.php",
             "before_state": "pending", "after_state": "executed", "rc": 0, "decision": "executed"},
        )
        repeated = executor.execute(str(self.root), plan, facts_provider=provider)
        self.assertEqual(repeated["patches"][0]["migrations"][0]["decision"], "already")
        self.assertEqual(repeated["patches"][0]["migrations"][0]["after_state"], "executed")

    def test_completed_state_accepts_historical_source_without_reapplying_payload(self):
        plan = self.migration_plan(run_id="historical-completed")
        migration_path = plan["patches"][0]["doctrine_migrations"][0]["source_path"]
        source_sha = hashlib.sha256((self.root / migration_path).read_bytes()).hexdigest()
        plan["patches"][0]["completed_state"] = {
            "schema": "mcd-mautic-patch-completed-state-v1",
            "source_files": [{"path": migration_path, "sha256": ["0" * 64, source_sha, "f" * 64]}],
            "migrations": [{"fqcn": MIGRATION, "table_suffix": "migrations",
                             "version_column": "version", "encoding": "fqcn_utf8"}],
            "predicates": [
                {"kind": "column_nullability", "table_suffix": "user_preferences",
                 "column": "preferences", "expected": "not_null"},
                {"kind": "column_null_count", "table_suffix": "user_preferences",
                 "column": "preferences", "expected": 0},
            ],
        }
        provider = CompletedStateProvider(plan, matched=True)
        before = self.source.read_bytes()
        admission = executor.atomic_preflight(str(self.root), plan, facts_provider=provider)
        result = executor.execute(str(self.root), plan, facts_provider=provider,
                                  accepted_facts=admission["facts_receipt"])
        self.assertEqual(result["patches"][0]["decision"], "already")
        self.assertEqual(self.source.read_bytes(), before)
        self.assertEqual(provider.executed, [])

    def test_completed_state_mismatch_falls_back_to_normal_pending_path(self):
        plan = self.migration_plan(run_id="historical-mismatch")
        migration_path = plan["patches"][0]["doctrine_migrations"][0]["source_path"]
        plan["patches"][0]["completed_state"] = {
            "schema": "mcd-mautic-patch-completed-state-v1",
            "source_files": [{"path": migration_path, "sha256": ["0" * 64]}],
            "migrations": [{"fqcn": MIGRATION, "table_suffix": "migrations",
                             "version_column": "version", "encoding": "fqcn_utf8"}],
            "predicates": [{"kind": "column_null_count", "table_suffix": "user_preferences",
                             "column": "preferences", "expected": 0}],
        }
        provider = CompletedStateProvider(plan, matched=False)
        provider.states[MIGRATION] = "pending"
        admission = executor.atomic_preflight(str(self.root), plan, facts_provider=provider)
        result = executor.execute(str(self.root), plan, facts_provider=provider,
                                  accepted_facts=admission["facts_receipt"])
        self.assertEqual(result["patches"][0]["decision"], "applied")
        self.assertEqual(provider.executed, [MIGRATION])

    def test_completed_state_requires_bound_observation_receipt(self):
        plan = self.migration_plan(run_id="historical-missing-receipt")
        migration_path = plan["patches"][0]["doctrine_migrations"][0]["source_path"]
        plan["patches"][0]["completed_state"] = {
            "schema": "mcd-mautic-patch-completed-state-v1",
            "source_files": [{"path": migration_path, "sha256": "0" * 64}],
            "migrations": [{"fqcn": MIGRATION, "table_suffix": "migrations",
                             "version_column": "version", "encoding": "fqcn_utf8"}],
            "predicates": [{"kind": "column_null_count", "table_suffix": "user_preferences",
                             "column": "preferences", "expected": 0}],
        }
        class MissingProvider:
            def __call__(self, *_args, **_kwargs):
                return {"records": {}, "observations_sha256": "0" * 64}
        with self.assertRaisesRegex(executor.PatchPlanV3Error, "completed_state_observation_missing"):
            executor.atomic_preflight(str(self.root), plan, facts_provider=MissingProvider())

    def test_fixed_source_pending_migration_resumes_without_source_reapply(self):
        plan = self.migration_plan()
        self.source.write_bytes(b"after\n")
        inode = self.source.stat().st_ino
        provider = MigrationProvider()
        status = executor.execute(str(self.root), dict(plan, operation="status"), facts_provider=provider)
        self.assertEqual(status["patches"][0]["decision"], "migration_pending")
        result = executor.execute(str(self.root), plan, facts_provider=provider)
        self.assertEqual(result["patches"][0]["decision"], "applied")
        self.assertEqual(self.source.stat().st_ino, inode)
        self.assertEqual(provider.executed, [MIGRATION])

    def test_executed_declared_migration_is_idempotent_and_unrelated_is_untouched(self):
        plan = self.migration_plan()
        self.source.write_bytes(b"after\n")
        provider = MigrationProvider(state="executed")
        result = executor.execute(str(self.root), plan, facts_provider=provider)
        self.assertEqual(result["patches"][0]["decision"], "already")
        self.assertEqual(provider.executed, [])
        self.assertEqual(provider.states["Mautic\\Migrations\\Version20200101000000"], "pending")

    def test_applied_ledger_rechecks_and_resumes_pending_migration(self):
        plan = self.migration_plan(run_id="migration-ledger-recheck")
        provider = MigrationProvider()
        executor.execute(str(self.root), plan, facts_provider=provider)
        provider.states[MIGRATION] = "pending"
        result = executor.execute(str(self.root), plan, facts_provider=provider)
        self.assertEqual(provider.executed, [MIGRATION, MIGRATION])
        self.assertEqual(result["patches"][0]["migrations"][0]["decision"], "executed")
        self.assertEqual(result["patches"][0]["migrations"][0]["after_state"], "executed")

    def test_failed_migration_preserves_fixed_source_and_same_run_resumes(self):
        plan = self.migration_plan(run_id="migration-resume")
        provider = MigrationProvider(fail_once=True)
        with self.assertRaisesRegex(executor.PatchPlanV3Error, "declared_migration_failed"):
            executor.execute(str(self.root), plan, facts_provider=provider)
        self.assertEqual(self.source.read_bytes(), b"after\n")
        result = executor.execute(str(self.root), plan, facts_provider=provider)
        self.assertEqual(result["status"], "success")
        self.assertEqual(provider.executed, [MIGRATION, MIGRATION])

    def test_executed_migration_with_vulnerable_source_is_ambiguous(self):
        plan = self.migration_plan()
        provider = MigrationProvider(state="executed")
        with self.assertRaisesRegex(executor.PatchPlanV3Error, "migration_source_state_ambiguous"):
            executor.atomic_preflight(str(self.root), plan, facts_provider=provider)
        self.assertEqual(self.source.read_bytes(), b"before\n")

    def test_declared_migration_validation_rejects_mismatched_source_basename(self):
        plan = self.migration_plan()
        plan["patches"][0]["doctrine_migrations"][0]["source_path"] = "docroot/app/fixture.txt"
        with self.assertRaisesRegex(executor.PatchPlanV3Error, "doctrine_migration_invalid"):
            executor.execute(str(self.root), plan, facts_provider=MigrationProvider())

    def test_bound_migration_executor_invokes_only_exact_up_command(self):
        from mcd_agent.mautic_patch_fact_binding import bound_provider
        (self.root / "bin").mkdir()
        (self.root / "bin/console").write_text("fixture", encoding="utf-8")
        (self.root / "composer.json").write_text("{}", encoding="utf-8")
        (self.root / "docroot/plugins").mkdir(parents=True)
        config = SimpleNamespace(php_bin="/usr/local/bin/php", command_timeout_sec=321,
                                 mautic_run_as_user="www-data")
        provider = bound_provider(config, str(self.root / "docroot"))
        declaration = self.migration_plan()["patches"][0]["doctrine_migrations"][0]
        cached = SimpleNamespace(runtime_php_bin=None, runtime_user=None, console_path=str(self.root.resolve() / "bin/console"))
        with patch("mcd_agent.mautic_local_context.load_cached_install", return_value=cached), \
             patch("mcd_agent.mautic_local_context.cached_local_context", return_value={"layout": {"project_root": str(self.root.resolve())}}), \
             patch("mcd_agent.executor.execute_mautic_command_template", return_value=(0, "ignored")) as run:
            self.assertEqual(provider.execute_declared_migration(declaration), 0)
        self.assertEqual(run.call_args.kwargs, {
            "php_bin": "/usr/local/bin/php",
            "root": str(self.root.resolve()),
            "console_path": str(self.root.resolve() / "bin/console"),
            "template": "doctrine:migrations:execute {fqcn} --up",
            "timeout_sec": 321,
            "run_as_user": "www-data",
            "fqcn": MIGRATION,
        })
    def test_mixed_gate_groups_are_ambiguous_even_when_one_group_is_complete(self):
        path = self.root / "docroot/app/mixed.txt"
        path.write_bytes(b"vulnerable-a\nvulnerable-b\nfixed-a\n")
        record = {
            "gate": [
                {"group": "vulnerable", "kind": "exact_count", "path": "docroot/app/mixed.txt", "needle": "vulnerable-a", "expected_count": 1},
                {"group": "vulnerable", "kind": "exact_count", "path": "docroot/app/mixed.txt", "needle": "vulnerable-b", "expected_count": 1},
                {"group": "fixed", "kind": "exact_count", "path": "docroot/app/mixed.txt", "needle": "fixed-a", "expected_count": 1},
                {"group": "fixed", "kind": "exact_count", "path": "docroot/app/mixed.txt", "needle": "fixed-b", "expected_count": 1},
            ],
        }
        state, _rows = executor._record_state(self.root, record)
        self.assertEqual(state, "ambiguous")

        path.write_bytes(b"fixed-a\nfixed-b\nvulnerable-a\n")
        state, _rows = executor._record_state(self.root, record)
        self.assertEqual(state, "ambiguous")

    def test_unexecuted_phase_source_gates_do_not_prevent_applied_phase_restore(self):
        plan = _plan()
        plan.update(trigger="upgrade_lifecycle", phase="dependency_update_preflight", source_version="7.1.3", target_version="7.2.1")
        first = plan["patches"][0]
        first.update(triggers=["upgrade_lifecycle"], phases=["before_cache_warmup"])
        import copy
        second = copy.deepcopy(first)
        second.update(id="UNEXECUTED-PHASE", phase_order=first["phase_order"] + 1,
                      phases=["before_doctrine_migrations"], source_paths=["docroot/app/second.txt"], payload_path="fixtures/second.patch")
        path = self.root / "docroot/app/second.txt"
        path.write_bytes(b"before\n")
        for gate in second["gate"]:
            gate["path"] = "docroot/app/second.txt"
        data = base64.b64decode(plan["payloads"][0]["content_base64"]).replace(b"docroot/app/fixture.txt", b"docroot/app/second.txt")
        plan["patches"].append(second)
        plan["payloads"].append({"path": second["payload_path"], "sha256": hashlib.sha256(data).hexdigest(), "content_base64": base64.b64encode(data).decode()})
        executor.execute(str(self.root), plan, phase="before_cache_warmup")
        executor.execute(str(self.root), dict(plan, operation="rollback"))
        self.assertEqual(self.source.read_bytes(), b"before\n")
        self.assertEqual(path.read_bytes(), b"before\n")

    def test_gate_only_common_identity_files_are_never_rewritten_and_guard_rollback(self):
        plan = _plan()
        identity = self.root / "docroot/app/identity.json"
        identity.write_bytes(b"identity\n")
        identity.chmod(0o440)
        stat_before = identity.stat()
        record = plan["patches"][0]
        record["source_paths"].append("docroot/app/identity.json")
        record["gate_logic"] = "vulnerable_all; fixed_all; mixed_or_unknown=error"
        for group in ("vulnerable", "fixed"):
            record["gate"].append({"group": group, "kind": "sha256", "path": "docroot/app/identity.json", "expected_sha256": hashlib.sha256(b"identity\n").hexdigest()})
        executor.execute(str(self.root), plan)
        self.assertEqual(identity.stat().st_ino, stat_before.st_ino)
        self.assertEqual(identity.stat().st_mode, stat_before.st_mode)
        identity.chmod(0o600)
        identity.write_bytes(b"changed identity\n")
        with self.assertRaisesRegex(executor.PatchPlanV3Error, "identity_gate_mismatch"):
            executor.execute(str(self.root), dict(plan, operation="rollback"))
        self.assertEqual(self.source.read_bytes(), b"after\n")

    def test_unsupported_parameters_cannot_silently_drop_required_predicates(self):
        plan = _plan()
        plan["patches"][0]["parameters"] = {"migration_pending": "undeclared"}
        with self.assertRaisesRegex(executor.PatchPlanV3Error, "parameters_not_supported"):
            executor.execute(str(self.root), plan)
        self.assertEqual(self.source.read_bytes(), b"before\n")

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / "docroot/app/fixture.txt"
        self.source.parent.mkdir(parents=True)
        self.source.write_bytes(b"before\n")
        self.source.chmod(0o640)

    def tearDown(self):
        self.temp.cleanup()

    def test_db_only_runs_declared_migrations_without_reapplying_source(self):
        plan = self.migration_plan(run_id="db-only-run")
        plan["source_version"] = "7.1.3"
        plan["target_version"] = "7.2.1"
        plan["trigger"] = "upgrade_lifecycle"
        plan["phase"] = "before_doctrine_migrations"
        plan["patches"][0]["triggers"] = ["upgrade_lifecycle"]
        plan["patches"][0]["phases"] = ["before_doctrine_migrations"]
        self.source.write_bytes(b"after\n")
        plan["execution_mode"] = "db_only"
        plan["core_receipt"] = {
            "schema": "mcd-mautic-upgrade-core-receipt-v1",
            "status": "success",
            "instance_uid": "fixture-instance",
            "run_id": "db-only-run",
            "application_root": str(self.root),
            "source_version": "7.1.3",
            "target_version": "7.2.1",
            "artifact_sha256": "sha256:" + "a" * 64,
            "manifest_sha256": "sha256:" + "b" * 64,
            "file_set_sha256": "sha256:" + "c" * 64,
            "activation_receipt_sha256": "sha256:" + "d" * 64,
        }
        provider = MigrationProvider()
        before = self.source.read_bytes()
        result = executor.execute(str(self.root), plan, facts_provider=provider,
                                  phase="before_doctrine_migrations")
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["execution_mode"], "db_only")
        self.assertFalse(result["source_mutation"])
        self.assertEqual(self.source.read_bytes(), before)
        self.assertEqual(provider.executed, [MIGRATION])
        self.assertEqual(result["patches"][0]["migrations"][0]["after_state"], "executed")

    def test_db_only_rejects_source_that_is_not_already_fixed(self):
        plan = self.migration_plan(run_id="db-only-vulnerable")
        plan["source_version"] = "7.1.3"
        plan["target_version"] = "7.2.1"
        plan["trigger"] = "upgrade_lifecycle"
        plan["phase"] = "before_doctrine_migrations"
        plan["patches"][0]["triggers"] = ["upgrade_lifecycle"]
        plan["patches"][0]["phases"] = ["before_doctrine_migrations"]
        plan["execution_mode"] = "db_only"
        plan["core_receipt"] = {
            "schema": "mcd-mautic-upgrade-core-receipt-v1", "status": "success",
            "instance_uid": "fixture-instance", "run_id": "db-only-vulnerable",
            "application_root": str(self.root), "source_version": "7.1.3",
            "target_version": "7.2.1", "artifact_sha256": "sha256:" + "a" * 64,
            "manifest_sha256": "sha256:" + "b" * 64, "file_set_sha256": "sha256:" + "c" * 64,
            "activation_receipt_sha256": "sha256:" + "d" * 64,
        }
        with self.assertRaisesRegex(executor.PatchPlanV3Error, "db_only_source_not_fixed"):
            executor.execute(str(self.root), plan, facts_provider=MigrationProvider(),
                             phase="before_doctrine_migrations")
        self.assertEqual(self.source.read_bytes(), b"before\n")

    def test_verify_is_read_only_and_apply_is_idempotent_then_rollback_restores_metadata(self):
        plan = _plan()
        verify = dict(plan, operation="verify")
        result = executor.execute(str(self.root), verify)
        self.assertEqual(result["status"], "success")
        self.assertEqual(self.source.read_bytes(), b"before\n")

        applied = executor.execute(str(self.root), plan)
        self.assertEqual(applied["status"], "success")
        self.assertEqual(self.source.read_bytes(), b"after\n")
        self.assertEqual(self.source.stat().st_mode & 0o777, 0o640)
        repeated = executor.execute(str(self.root), plan)
        self.assertEqual(repeated["status"], "success")
        self.assertEqual(self.source.read_bytes(), b"after\n")

        rollback_plan = dict(plan, operation="rollback")
        restored = executor.execute(str(self.root), rollback_plan)
        self.assertEqual(restored["rollback_succeeded"], True)
        self.assertEqual(self.source.read_bytes(), b"before\n")
        self.assertEqual(self.source.stat().st_mode & 0o777, 0o640)

    def test_wrong_or_external_after_state_fails_closed_without_overwrite(self):
        plan = _plan()
        executor.execute(str(self.root), plan)
        self.source.write_bytes(b"operator-change\n")
        rollback_plan = dict(plan, operation="rollback")
        with self.assertRaisesRegex(executor.PatchPlanV3Error, "after_hash_mismatch"):
            executor.execute(str(self.root), rollback_plan)
        self.assertEqual(self.source.read_bytes(), b"operator-change\n")

    def test_phase_plan_and_payload_path_are_validated_before_mutation(self):
        plan = _plan()
        plan["patches"][0]["payload_path"] = "../outside.patch"
        with self.assertRaisesRegex(executor.PatchPlanV3Error, "patch_payload_reference_invalid"):
            executor.execute(str(self.root), plan)
        self.assertEqual(self.source.read_bytes(), b"before\n")

    def test_new_file_is_removed_on_rollback(self):
        plan = _plan()
        target_rel = "docroot/app/new-fixture.txt"
        target = self.root / target_rel
        plan["patches"][0]["source_paths"] = [target_rel]
        plan["patches"][0]["gate"] = [
            {"group": "vulnerable", "kind": "path_state", "path": target_rel, "expected_state": "absent"},
            {"group": "fixed", "kind": "exact_count", "path": target_rel, "needle": "created", "expected_count": 1},
        ]
        plan["patches"][0]["gate_logic"] = "vulnerable_exactly_one; fixed_exactly_one; mixed_or_unknown=error"
        patch_bytes = (
            b"diff --git a/docroot/app/new-fixture.txt b/docroot/app/new-fixture.txt\n"
            b"new file mode 100644\n"
            b"--- /dev/null\n"
            b"+++ b/docroot/app/new-fixture.txt\n"
            b"@@ -0,0 +1 @@\n"
            b"+created\n"
        )
        plan["payloads"][0]["path"] = "fixtures/create.patch"
        plan["patches"][0]["payload_path"] = "fixtures/create.patch"
        _payload(plan, patch_bytes)
        executor.execute(str(self.root), plan)
        self.assertEqual(target.read_bytes(), b"created\n")
        restored = executor.execute(str(self.root), dict(plan, operation="rollback"))
        self.assertTrue(restored["rollback_succeeded"])
        self.assertFalse(target.exists())

    def test_path_state_present_and_sha256_gates_use_exact_file_bytes(self):
        plan = _plan()
        plan["patches"][0]["gate_logic"] = "vulnerable_all; fixed_all; mixed_or_unknown=error"
        before_sha = hashlib.sha256(b"before\n").hexdigest()
        after_sha = hashlib.sha256(b"after\n").hexdigest()
        path = "docroot/app/fixture.txt"
        plan["patches"][0]["gate"] = [
            {"group": "vulnerable", "kind": "path_state", "path": path, "expected_state": "present"},
            {"group": "vulnerable", "kind": "sha256", "path": path, "expected_sha256": before_sha},
            {"group": "fixed", "kind": "path_state", "path": path, "expected_state": "present"},
            {"group": "fixed", "kind": "sha256", "path": path, "expected_sha256": after_sha},
        ]
        result = executor.execute(str(self.root), plan)
        self.assertEqual(result["status"], "success")
        self.assertEqual(hashlib.sha256(self.source.read_bytes()).hexdigest(), after_sha)

    def test_sha256_mismatch_fails_closed_without_mutation(self):
        plan = _plan()
        path = "docroot/app/fixture.txt"
        plan["patches"][0]["gate"] = [
            {"group": "vulnerable", "kind": "sha256", "path": path, "expected_sha256": "0" * 64},
            {"group": "fixed", "kind": "sha256", "path": path, "expected_sha256": hashlib.sha256(b"after\n").hexdigest()},
        ]
        with self.assertRaisesRegex(executor.PatchPlanV3Error, "ambiguous"):
            executor.execute(str(self.root), plan)
        self.assertEqual(self.source.read_bytes(), b"before\n")

    def test_fixed_gate_failure_keeps_observed_gate_evidence(self):
        plan = _plan()
        plan["patches"][0]["gate"][1]["needle"] = "not-produced-by-payload"
        with self.assertRaisesRegex(executor.PatchPlanV3Error, "patch_fixed_gate_failed") as raised:
            executor.execute(str(self.root), plan)
        self.assertEqual(raised.exception.evidence["failure"]["id"], "FIXTURE-GENERIC-PATCH")
        gates = raised.exception.evidence["failure"]["gates"]
        self.assertEqual(gates[0]["group"], "vulnerable")
        self.assertEqual(gates[1]["group"], "fixed")
        self.assertEqual(gates[1]["actual"], 0)
        self.assertEqual(raised.exception.evidence["completed"], [])
        self.assertEqual(self.source.read_bytes(), b"before\n")

    def test_declared_legacy_backup_is_read_only_until_safe_generic_rollback(self):
        plan = _plan()
        self.source.write_bytes(b"after\n")
        backup = self.source.with_name(self.source.name + ".mcd-import-tag-713.bak")
        backup.write_bytes(b"before\n")
        metadata_path = self.source.with_name(self.source.name + ".mcd-import-tag-713.json")
        metadata = {
            "patch": "mautic-7.1.3-import-tag-detach-v1",
            "path": str(self.source.resolve()),
            "original_sha256": hashlib.sha256(b"before\n").hexdigest(),
            "patched_sha256": hashlib.sha256(b"after\n").hexdigest(),
        }
        metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
        plan["patches"][0]["legacy_state"] = {
            "kind": "backup_file_with_metadata",
            "backup_suffix": ".mcd-import-tag-713.bak",
            "metadata_suffix": ".mcd-import-tag-713.json",
            "metadata_fields": {
                "marker": "patch",
                "path": "path",
                "original_sha256": "original_sha256",
                "applied_sha256": "patched_sha256",
            },
            "expected_marker": "mautic-7.1.3-import-tag-detach-v1",
        }
        status = executor.execute(str(self.root), dict(plan, operation="status"))
        self.assertTrue(status["patches"][0]["legacy_rollback_source_validated"])
        self.assertFalse((self.root / ".mcd").exists())
        rollback = executor.execute(str(self.root), dict(plan, operation="rollback", run_id="legacy-import-rollback"))
        self.assertTrue(rollback["rollback_succeeded"])
        self.assertEqual(self.source.read_bytes(), b"before\n")

    def test_legacy_metadata_mismatch_fails_closed(self):
        plan = _plan()
        self.source.write_bytes(b"after\n")
        backup = self.source.with_name(self.source.name + ".mcd-import-tag-713.bak")
        backup.write_bytes(b"before\n")
        metadata_path = self.source.with_name(self.source.name + ".mcd-import-tag-713.json")
        metadata_path.write_text(json.dumps({"patch": "wrong"}), encoding="utf-8")
        plan["patches"][0]["legacy_state"] = {
            "kind": "backup_file_with_metadata",
            "backup_suffix": ".mcd-import-tag-713.bak",
            "metadata_suffix": ".mcd-import-tag-713.json",
            "metadata_fields": {
                "marker": "patch",
                "path": "path",
                "original_sha256": "original_sha256",
                "applied_sha256": "patched_sha256",
            },
            "expected_marker": "mautic-7.1.3-import-tag-detach-v1",
        }
        with self.assertRaisesRegex(executor.PatchPlanV3Error, "legacy_state_metadata_mismatch"):
            executor.execute(str(self.root), dict(plan, operation="status"))
        self.assertEqual(self.source.read_bytes(), b"after\n")


if __name__ == "__main__":
    unittest.main()
