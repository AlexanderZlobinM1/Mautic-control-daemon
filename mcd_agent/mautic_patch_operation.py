"""Reference-only patch operations over the active instance cache and one catalog."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from pathlib import Path

from mcd_agent.mautic_local_context import load_cached_install, cached_local_context
from mcd_agent.mautic_patch_public_catalog import fetch_catalog, internal_plan, select_records
from mcd_agent.mautic_patch_plan_v3 import atomic_preflight, execute

SCHEMA = "mcd-mautic-patch-operation-v1"


def _failure_diagnostic(error):
    """Forward only the already sanitized migration-observer aggregate."""
    reason, separator, raw = str(error).partition(";diagnostic=")
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,127}", reason):
        return "patch_operation_failed", None
    if not separator or not reason.startswith("fact_migration_") or len(raw) > 2048:
        return reason, None
    try:
        value = json.loads(raw)
    except ValueError:
        return reason, None
    counts = {"v", "length", "rows", "same", "fqcn", "legacy", "unknown", "exact",
              "alias", "literal", "raw_dup", "logical_dup", "unsafe"}
    categories = {"null", "non_string", "empty", "oversize", "invalid_utf8", "non_ascii",
                  "whitespace", "legacy_timestamp", "invalid_calendar", "numeric_other", "fqcn",
                  "repeated_separator", "leading_namespace", "trailing_namespace", "slash_separator",
                  "unqualified_identifier", "other"}
    if (not isinstance(value, dict) or set(value) != counts | {"category", "type"}
            or value.get("v") != 2 or value.get("category") not in categories
            or value.get("type") not in {"null", "str", "bytes", "bool", "int", "float", "other"}
            or any(not (type(value[key]) is int and 0 <= value[key] <= 10001
                        or key == "length" and value[key] is None) for key in counts)):
        return reason, None
    return reason, value


def _persist_operation_receipt(context, receipt):
    run_id, phase = receipt.get("run_id"), receipt.get("phase")
    if (not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", run_id)
            or phase is not None and (not isinstance(phase, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", phase))):
        return
    try:
        from mcd_agent.mautic_patch_runtime import _save_local_receipt
        suffix = "." + phase if phase else ""
        receipt["receipt_path"] = str(_save_local_receipt(
            Path(context["context"]["application_root"]), run_id + suffix, receipt))
        receipt["receipt_persistence"] = {"status": "saved"}
    except Exception as exc:
        # A terminal operation must never be rerun because its audit write failed.
        receipt["receipt_persistence"] = {"status": "failed", "reason": type(exc).__name__}


def run(config, *, instance_uid, run_id, operation="apply", patch_ids=None,
        phase=None, target_version=None, catalog_sha256=None, trigger="operator_action",
        reconcile=True, execution_mode="normal", core_receipt_path=None):
    from contextlib import nullcontext
    from mcd_agent.source_operation import source_operation_lease
    lease = source_operation_lease(config) if operation in {"apply", "rollback"} else nullcontext()
    with lease:
        from mcd_agent.maintenance_mode import instance_dispatch_fence
        from mcd_agent.mautic_upgrade_runtime import owns_admission
        try:
            install = load_cached_install(config, instance_uid=instance_uid)
            fence = instance_dispatch_fence(config, install.root) if operation in {"apply", "rollback"} else nullcontext(True)
            with fence as admitted:
                if not admitted and not owns_admission(config, install.root, run_id):
                    raise ValueError("instance_maintenance_admission_blocked")
                return _run(config, instance_uid=instance_uid, run_id=run_id, operation=operation,
                    patch_ids=patch_ids, phase=phase, target_version=target_version,
                    catalog_sha256=catalog_sha256, trigger=trigger, reconcile=reconcile,
                    execution_mode=execution_mode, core_receipt_path=core_receipt_path)
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
            reason = str(exc)
            code, _diagnostic = _failure_diagnostic(exc)
            return dict(schema=SCHEMA, status="error", operation=operation,
                instance_uid=instance_uid, run_id=run_id, phase=phase, selected=[], records=[],
                reason=code, error_code=code)


def _run(config, *, instance_uid, run_id, operation="apply", patch_ids=None,
        phase=None, target_version=None, catalog_sha256=None, trigger="operator_action",
        reconcile=True, execution_mode="normal", core_receipt_path=None):
    receipt = dict(schema=SCHEMA, status="error", operation=operation,
        instance_uid=instance_uid, run_id=run_id, phase=phase, selected=[], records=[])
    context = None
    try:
        if (operation not in {"status", "verify", "apply", "rollback"}
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", str(run_id or ""))):
            raise ValueError("patch_operation_or_run_invalid")
        if execution_mode not in {"normal", "db_only"} or (execution_mode == "db_only" and operation != "apply"):
            raise ValueError("patch_execution_mode_invalid")
        if catalog_sha256 is not None and not re.fullmatch(r"[0-9a-f]{64}", catalog_sha256):
            raise ValueError("patch_catalog_sha256_invalid")
        install = load_cached_install(config, instance_uid=instance_uid)
        receipt["instance_uid"] = install.instance_uid
        context = cached_local_context(install)
        source = context["source_version"]
        target = target_version or source
        from mcd_agent.mautic_upgrade_runtime import active_context
        active = active_context(config, install.instance_uid, run_id)
        core_receipt = None
        skeleton = None
        deferred_ids = None
        if active is not None:
            if (active.get("target_version") != target or active.get("root") != install.root
                    or source not in {active.get("source_version"), target} or phase is None):
                raise ValueError("patch_target_not_bound_to_active_upgrade")
            source = active["source_version"]
            trigger = "upgrade_lifecycle"
            from mcd_agent.mautic_upgrade_runtime import owns_admission
            if not owns_admission(config, install.root, run_id):
                raise ValueError("patch_upgrade_admission_not_owned")
        elif target != source:
            raise ValueError("patch_target_not_bound_to_active_upgrade")
        if execution_mode == "db_only":
            if active is None or not core_receipt_path or not phase:
                raise ValueError("patch_db_only_core_receipt_required")
            if not owns_admission(config, install.root, run_id):
                raise ValueError("patch_db_only_upgrade_admission_not_owned")
            from mcd_agent.upgrade_skeleton import (
                bound_descriptor, deferred_phase_record_ids,
                load_core_receipt, validate_core_receipt_against_skeleton,
            )
            core_receipt = load_core_receipt(
                core_receipt_path,
                expected_run_id=run_id,
                expected_instance_uid=install.instance_uid,
                expected_root=install.root,
                expected_target=target,
            )
            skeleton = bound_descriptor(config, instance_uid=install.instance_uid, run_id=run_id)
            validate_core_receipt_against_skeleton(core_receipt, skeleton)
            deferred_ids = deferred_phase_record_ids(skeleton, phase=phase)
            bound_catalog_sha = str(skeleton["catalog_sha256"])
            if catalog_sha256 is not None and catalog_sha256 != bound_catalog_sha:
                raise ValueError("patch_db_only_catalog_binding_mismatch")
            catalog_sha256 = bound_catalog_sha
            if patch_ids is not None and set(patch_ids) != set(deferred_ids):
                raise ValueError("patch_db_only_patch_selection_mismatch")
        catalog = fetch_catalog(config, expected_sha256=catalog_sha256)
        receipt.update(source_version=source, target_version=target,
            catalog_revision=catalog["revision"], catalog_sha256=catalog["sha256"])
        if execution_mode == "db_only":
            if deferred_ids:
                records = select_records(catalog, version=target, install_type=install.install_type,
                    patch_ids=deferred_ids, phase=phase, trigger=trigger)
                if {row["id"] for row in records} != set(deferred_ids):
                    raise ValueError("patch_db_only_patch_selection_mismatch")
            else:
                records = []
        else:
            records = select_records(catalog, version=target, install_type=install.install_type,
                patch_ids=patch_ids, phase=phase, trigger=trigger)
        receipt["selected"] = [record["id"] for record in records]
        if operation == "status":
            from mcd_agent.patch_inventory import runtime_key
            from mcd_agent.state_db import connect_state_db
            connection = connect_state_db(config.state_db_path)
            try:
                row = connection.execute("SELECT payload_json FROM runtime_sync WHERE key=?", (runtime_key(install.instance_uid),)).fetchone() if connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='runtime_sync'").fetchone() else None
                observed = json.loads(row[0]) if row else {}
            finally:
                connection.close()
            from mcd_agent.mautic_patch_resolution import canonical_json_sha256
            facts = {row["id"]: row for row in observed.get("patches", [])}
            receipt["records"] = []
            for record in records:
                fact = facts.get(record["id"], {})
                fingerprint = canonical_json_sha256(record)
                current = (observed.get("status") == "ok" and observed.get("root") == install.root
                    and str(fact.get("package_fingerprint", "")).removeprefix("sha256:") == fingerprint)
                receipt["records"].append(dict(id=record["id"], decision=fact.get("state", "unknown") if current else "unknown",
                    available=True, phases=record["phases"]))
            receipt["status"] = "success"
            return receipt
        groups = {}
        for record in records:
            selected_phase = phase or record["phases"][0]
            groups.setdefault(selected_phase, []).append(record)
        plans = []
        for selected_phase, selected in groups.items():
            # Existing phase journal identity; public run id remains unchanged.
            engine_run = hashlib.sha256(json.dumps([run_id, selected_phase,
                [row["id"] for row in selected]], separators=(",", ":")).encode()).hexdigest()
            plan = internal_plan(catalog, selected, source_version=source, target_version=target,
                install_type=install.install_type, trigger=trigger, phase=selected_phase,
                operation=operation, run_id=engine_run, execution_context={
                    "instance_uid": install.instance_uid, **{key: context["context"][key]
                        for key in ("application_root", "table_prefix")}},
                execution_mode=execution_mode, core_receipt=core_receipt)
            from mcd_agent.mautic_patch_fact_binding import needs_facts, bound_provider
            provider = bound_provider(config, install.root) if needs_facts(plan) else None
            # Validate every selected phase and closure before the first write.
            from mcd_agent.mautic_patch_plan_v3 import _validate_plan
            _validate_plan(plan)
            admission = {}
            if operation == "apply":
                root = context["context"]["application_root"]
                if execution_mode == "db_only":
                    admission = atomic_preflight(root, plan, facts_provider=provider)
                else:
                    admission = execute(root, dict(plan, operation="verify"), phase=selected_phase,
                        observed_major=int(target.split(".")[0]), facts_provider=provider)
            plans.append((plan, provider, admission))
        for plan, provider, admission in plans:
            result = execute(context["context"]["application_root"], plan,
                phase=plan["phase"], observed_major=int(target.split(".")[0]), facts_provider=provider,
                accepted_facts=admission.get("facts_receipt"))
            receipt["records"].extend({key: row[key] for key in ("id", "decision", "gates", "migrations") if key in row}
                for row in result.get("patches", []))
            if result.get("status") != "success":
                raise ValueError("patch_execution_failed")
        receipt["status"] = "success"
        if execution_mode != "normal":
            receipt["execution_mode"] = execution_mode
            receipt["core_receipt"] = core_receipt
        if operation in {"apply", "rollback"} and records:
            _persist_operation_receipt(context, receipt)
        if operation in {"apply", "rollback"} and reconcile:
            try:
                from mcd_agent.state_push import sync_patch_inventory_after_operation
                receipt["inventory_reconciliation"] = sync_patch_inventory_after_operation(config,
                    reason="mautic-patch-" + operation, instance_uid=install.instance_uid, root=install.root)
            except Exception as exc:
                receipt["inventory_reconciliation"] = dict(status="pending", reason=type(exc).__name__)
        return receipt
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, sqlite3.Error) as exc:
        receipt["reason"], diagnostic = _failure_diagnostic(exc)
        receipt["error_code"] = receipt["reason"]
        if diagnostic is not None:
            receipt["diagnostic"] = diagnostic
        evidence = getattr(exc, "evidence", None)
        if isinstance(evidence, dict):
            failure = evidence.get("failure")
            if isinstance(failure, dict) and failure.get("id") in receipt["selected"]:
                receipt["records"].append(dict(id=failure["id"], decision="error", gates=failure.get("gates", [])))
        if context is not None and operation in {"apply", "rollback"}:
            _persist_operation_receipt(context, receipt)
        return receipt


def interactive(config, instance_uid, *, ask=input, display=print):
    """The CLI menu is a consumer of the same status/apply route as MCC."""
    labels = {"installed": "Установлен", "missing": "Доступен", "unknown": "Статус неизвестен"}
    while True:
        status = run(config, instance_uid=instance_uid, run_id="cli-status-" + uuid.uuid4().hex, operation="status")
        if status["status"] != "success":
            display("Патчи недоступны: " + status.get("reason", "patch_status_failed"))
            return 2
        records = status["records"]
        display("Патчи")
        for index, row in enumerate(records, 1):
            display(f"{index}. {row['id']} — {labels.get(row['decision'], row['decision'])}")
        display("0. Назад")
        choice = ask("Номер патча для применения (r — обновить список): ").strip().lower()
        if choice in {"0", "q", "quit", "exit"}:
            return 0
        if choice == "r":
            continue
        if not choice.isdigit() or not 1 <= int(choice) <= len(records):
            display("Неизвестный пункт")
            continue
        result = run(config, instance_uid=instance_uid, run_id="cli-patch-" + uuid.uuid4().hex,
            operation="apply", patch_ids=[records[int(choice) - 1]["id"]])
        display(json.dumps(result, ensure_ascii=False, indent=2))
