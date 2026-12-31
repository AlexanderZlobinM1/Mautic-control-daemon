"""The registered wire adapter for the existing MCD migration phases."""
from __future__ import annotations

import re
from uuid import UUID

from mcd_agent import migration_database, scenario_sync
from mcd_agent.migration_relay import MigrationRelayError

OPERATION = "instance-migration"
CAPABILITY = "registered-instance-migration-v1"
SCHEMA = "mcd-instance-migration-phase-receipt-v1"
_COMMON = {"migration_id", "role", "phase", "expected_root", "expected_domain"}
_ADDITIONAL = {
    "source-probe": set(),
    "source-bind-identity": {"instance_uid", "instance_code", "os_catalog_sha256"},
    "source-maintenance-status": set(),
    "source-maintenance-pause": set(),
    "source-maintenance-restore": set(),
    "source-drain": set(),
    "source-quiesce": set(),
    "source-files": set(),
    "source-database": set(),
    "source-finalize": set(),
    "source-restore": set(),
    "source-rescan": set(),
    "source-write-fallback": {"completion"},
    "target-preflight": {"domains", "instance_code", "runtime", "runtime_adapter", "install_type", "image_ref",
                         "php_minor", "target_db_name", "target_db_user", "os_catalog_sha256"},
    "target-import-preflight": set(),
    "target-receive-files": set(),
    "target-import-database": set(),
    "target-prepare": set(),
    "target-issue-certificate": set(),
    "target-write-fallback": {"completion"},
    "target-rescan": set(),
    "target-archive-cleanup": set(),
    "target-staging-cleanup": set(),
    "target-cleanup": set(),
}
INPUT_FIELDS = _COMMON.union(*_ADDITIONAL.values())
_READ_ONLY = {"source-probe", "source-maintenance-status", "source-drain", "target-preflight", "target-import-preflight"}
_SAFE_ERROR = re.compile(r"[a-z0-9_]{1,96}")


def available(cfg, registration) -> bool:
    """The selected provider must support the complete MCC migration sequence."""
    if not registration or not registration.get("catalog_credential"):
        return False
    required = {"target-issue-certificate", "target-staging-cleanup", *migration_database.DB_OPERATIONS}
    return required <= scenario_sync.migration_provider_operations(cfg)


def accepts_identity_adoption(operation: str, inputs: dict) -> bool:
    return operation == OPERATION and inputs.get("phase") == "source-bind-identity"


def _participant(cfg, job, inputs, registration):
    from mcd_agent.migration_participant import MigrationParticipant

    if (not registration or job["generation"] != registration.get("generation")
            or job["host_uid"] != registration.get("host_uid")):
        raise ValueError("migration_registration_changed")
    phase, migration_id, role = (inputs.get(key) for key in ("phase", "migration_id", "role"))
    if not isinstance(phase, str) or phase not in _ADDITIONAL or set(inputs) != _COMMON | _ADDITIONAL[phase]:
        raise ValueError("migration_phase_input_invalid")
    try:
        valid_id = isinstance(migration_id, str) and str(UUID(migration_id)) == migration_id
    except ValueError:
        valid_id = False
    if not valid_id or job["run_id"] != migration_id or role != phase.split("-", 1)[0]:
        raise ValueError("migration_phase_binding_invalid")
    for field in ("expected_root", "expected_domain"):
        if not isinstance(inputs[field], str) or not inputs[field]:
            raise ValueError("migration_phase_binding_invalid")
    return MigrationParticipant(cfg, registration, migration_id, role, job["instance_uid"],
                                inputs["expected_root"], inputs["expected_domain"])


def validate(cfg, job, inputs, registration) -> None:
    if not available(cfg, registration):
        raise ValueError("migration_provider_unavailable")
    try:
        _participant(cfg, job, inputs, registration)
    except MigrationRelayError as exc:
        raise ValueError(str(exc)) from exc


def execute(cfg, job, inputs, registration) -> dict:
    participant = _participant(cfg, job, inputs, registration)
    phase = inputs["phase"]
    arguments = {key: inputs[key] for key in _ADDITIONAL[phase]}
    receipt = {"schema": SCHEMA, "migration_id": participant.migration_id, "instance_uid": job["instance_uid"],
               "role": participant.role, "phase": phase, "mutation_state": "untouched" if phase in _READ_ONLY else "unknown"}
    try:
        native, stream = _execute_phase(participant, phase, arguments)
        if isinstance(native, dict):
            receipt["native_receipt"] = native
            if native.get("ok") is False or native.get("status") in {"error", "failed", "blocked"}:
                receipt["status"] = "blocked" if native.get("mutation_started") is False else "failed"
                code = native.get("error_code") or native.get("reason") or "migration_native_phase_rejected"
                receipt["error_code"] = (code if isinstance(code, str) and _SAFE_ERROR.fullmatch(code)
                                         else "migration_native_phase_rejected")
                return receipt
        if stream is not None:
            receipt["stream"] = stream
        receipt.update(status="succeeded", resume_boundary=phase)
        if phase not in _READ_ONLY:
            receipt["mutation_state"] = "committed"
    except (OSError, KeyError, TypeError, ValueError, RuntimeError) as exc:
        code = str(exc)
        receipt.update(status="failed", error_code=code if _SAFE_ERROR.fullmatch(code) else "migration_phase_failed")
    return receipt


def _execute_phase(participant, phase: str, arguments: dict) -> tuple[dict | None, dict | None]:
    native_actions = {
        "source-probe": participant.probe_source,
        "source-bind-identity": participant.bind_source,
        "source-drain": participant.drain_source,
        "source-rescan": participant.rescan,
        "source-write-fallback": participant.write_fallback,
        "target-preflight": participant.preflight_target,
        "target-import-preflight": participant.preflight_target_database,
        "target-prepare": participant.prepare_target,
        "target-issue-certificate": participant.issue_target_certificate,
        "target-write-fallback": participant.write_fallback,
        "target-rescan": participant.rescan,
        "target-cleanup": participant.cleanup_target,
        "target-staging-cleanup": participant.cleanup_staging,
        "target-archive-cleanup": participant.cleanup_archive,
    }
    if phase in native_actions:
        return native_actions[phase](**arguments), None
    if phase.startswith("source-maintenance-"):
        return participant.source_maintenance(phase), None
    if phase in {"source-files", "source-database"}:
        return None, participant.publish(phase.removeprefix("source-"))
    if phase in {"target-receive-files", "target-import-database"}:
        stream, native = (participant.receive_files() if phase == "target-receive-files"
                          else participant.import_database())
        return native, stream
    return participant.source_native_phase(phase), None
