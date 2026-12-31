"""Bind reusable native migration phases to one local participant and one release."""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
import secrets
from time import monotonic, sleep

from mcd_agent import instance_migrate, migration_database
from mcd_agent.api_instance_scenarios import _ensure_private_directory, _read, _write
from mcd_agent.instance_fallback import write_fallback
from mcd_agent.instance_identity import (
    adopt_mcc_instance_identity, validate_instance_code, validate_mcc_instance_uid, verified_migration_target,
)
from mcd_agent.inventory import InstanceInventory
from mcd_agent.mautic_local_context import load_cached_install
from mcd_agent.maintenance_mode import focused_running_observation, instance_maintenance
from mcd_agent.migration_relay import MigrationRelay, MigrationRelayError
from mcd_agent.migration_target_operation import target_operation_binding
from mcd_agent.secret_store import SecretStore
from mcd_agent.source_operation import source_operation_lease

_SOURCE_PHASES = {
    "source-quiesce": ("mcd-instance-migration-source-quiescence-receipt-v1", "quiescent"),
    "source-restore": ("mcd-instance-migration-source-restore-receipt-v1", "source_restored"),
    "source-finalize": ("mcd-instance-migration-source-finalize-receipt-v1", "complete"),
}
_DOMAIN = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?")


@dataclass(frozen=True)
class MigrationParticipant:
    """Trusted dispatcher inputs, with operation-specific data stored locally."""

    cfg: object
    registration: dict
    migration_id: str
    role: str
    instance_uid: str
    expected_root: str
    expected_domain: str

    def __post_init__(self):
        validate_mcc_instance_uid(self.instance_uid)
        MigrationRelay(self.registration, self.migration_id, "files")
        root = Path(self.expected_root)
        if (self.role not in {"source", "target"} or not root.is_absolute() or root == Path(root.anchor)
                or str(root.resolve()) != self.expected_root or not _DOMAIN.fullmatch(self.expected_domain)):
            raise MigrationRelayError("migration_participant_binding_invalid")

    @property
    def directory(self) -> Path:
        state = Path(self.cfg.state_db_path).resolve().parent
        directory = state / "registered-migrations"
        _ensure_private_directory(directory)
        directory = directory / self.migration_id
        _ensure_private_directory(directory)
        return directory

    def _binding(self, *, canonical_uid: str | None = None) -> dict:
        return {"role": self.role, "migration_id": self.migration_id,
                "generation": self.registration["generation"], "host_uid": self.registration["host_uid"],
                "instance_uid": canonical_uid or self.instance_uid, "root": self.expected_root, "domain": self.expected_domain}

    def _reservation(self) -> dict:
        try:
            record = _read(self.directory / "participant.json")
        except FileNotFoundError:
            raise MigrationRelayError("migration_participant_preflight_required") from None
        if any(record.get(field) != value for field, value in self._binding().items()):
            raise MigrationRelayError("migration_participant_binding_changed")
        migration_database._provider(self.cfg, record["os_catalog_sha256"])
        return record

    def _reserve(self, record: dict) -> None:
        path = self.directory / "participant.json"
        if path.exists() and _read(path) != record:
            raise MigrationRelayError("migration_participant_reservation_changed")
        _write(path, record)

    def _active_source(self):
        if self.role != "source":
            raise MigrationRelayError("migration_participant_role_invalid")
        install = load_cached_install(self.cfg, instance_uid=self.instance_uid)
        if (install.instance_uid != self.instance_uid or install.root != self.expected_root
                or install.primary_domain != self.expected_domain):
            raise MigrationRelayError("migration_source_binding_changed")
        return install

    def probe_source(self) -> dict:
        self._active_source()
        native = instance_migrate.collect_source_probe(self.cfg, selector=self.instance_uid)
        database = native.get("database", {})
        for key in ("error", "size_error"):
            if key in database:
                database[key] = "migration_database_observation_failed"
        return native

    def source_maintenance(self, phase: str) -> dict:
        with source_operation_lease(self.cfg):
            self._reservation()
            install = self._active_source()
            path = self.directory / "source-maintenance-before.json"
            if phase == "source-maintenance-status":
                native = instance_maintenance(self.cfg, install, action="status")
                if not path.exists():
                    _write(path, native)
                return _read(path)
            previous = _read(path)
            if phase == "source-maintenance-pause":
                if previous["active"]:
                    current = instance_maintenance(self.cfg, install, action="status")
                    if not current["active"] or current["changed_at"] != previous["changed_at"]:
                        raise MigrationRelayError("migration_source_maintenance_changed")
                    return {**current, "action": "on"}
                return instance_maintenance(self.cfg, install, action="on", operation_id=self.migration_id,
                                            exclusive_wait_sec=5)
            if phase != "source-maintenance-restore":
                raise MigrationRelayError("migration_source_maintenance_phase_invalid")
            current = instance_maintenance(self.cfg, install, action="status")
            if previous["active"]:
                if not current["active"]:
                    raise MigrationRelayError("migration_source_maintenance_changed")
                return {**current, "action": "on"}
            if not current["active"]:
                return {**current, "action": "off"}
            return instance_maintenance(self.cfg, install, action="off", expected_operation_id=self.migration_id,
                                        exclusive_wait_sec=5)

    def drain_source(self) -> dict:
        with source_operation_lease(self.cfg):
            self._reservation()
            install = self._active_source()
            deadline = monotonic() + 120
            while True:
                maintenance = instance_maintenance(self.cfg, install, action="status")
                if not maintenance["active"]:
                    raise MigrationRelayError("migration_source_maintenance_required")
                observation = focused_running_observation(self.cfg, install.root)
                if observation["drained"]:
                    return {**maintenance, **observation}
                if not observation["running_observation_complete"]:
                    raise MigrationRelayError("migration_source_drain_observation_unavailable")
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise MigrationRelayError("migration_source_drain_timeout")
                sleep(min(0.25, remaining))

    def source_native_phase(self, operation: str) -> dict:
        if operation not in _SOURCE_PHASES:
            raise MigrationRelayError("migration_source_phase_invalid")
        with source_operation_lease(self.cfg):
            record = self._reservation()
            install = self._active_source()
            domains = [self.expected_domain, *(domain for domain in install.domains if domain != self.expected_domain)]
            if operation == "source-quiesce" and not instance_maintenance(self.cfg, install, action="status")["active"]:
                raise MigrationRelayError("migration_source_maintenance_required")
            if operation == "source-finalize":
                proof = _read(self.directory / "source-quiesce.json")
                if proof.get("binding") != self._binding() or proof.get("status") != "succeeded":
                    raise MigrationRelayError("migration_source_quiesce_required")
            schema, phase = _SOURCE_PHASES[operation]
            native = self._os_phase(record, operation, schema=schema, phase=phase, domains=domains,
                                    root_field="source_root", instance_code=record["instance_code"])
            if native.get("run_id") != self.migration_id:
                raise MigrationRelayError("migration_native_source_receipt_binding_changed")
            _write(self.directory / (operation + ".json"),
                   {"status": "succeeded", "binding": self._binding(), "native_receipt": native})
            return native

    def _os_phase(self, record, operation, *, schema, phase, domains, root_field, instance_code, extra=()):
        provider = migration_database._provider(self.cfg, record["os_catalog_sha256"])
        native = migration_database._native_receipt(
            provider, operation, "--root", self.expected_root, "--domains-json", json.dumps(domains),
            "--instance-uid", self.instance_uid, "--instance-code", instance_code,
            "--run-id", self.migration_id, "--mcd-config", self.cfg.config_file_path,
            "--state-dir", str(self.directory), *extra, schema=schema, timeout_sec=600,
        )
        expected = {root_field: self.expected_root, "instance_uid": self.instance_uid,
                    "instance_code": instance_code, "domains": domains, "phase": phase}
        if native.get("ok") is not True or any(native.get(key) != value for key, value in expected.items()):
            raise MigrationRelayError("migration_native_receipt_binding_changed")
        return native

    def bind_source(self, *, instance_uid: str, instance_code: str, os_catalog_sha256: str) -> dict:
        if self.role != "source":
            raise MigrationRelayError("migration_participant_role_invalid")
        uid, code = validate_mcc_instance_uid(instance_uid), validate_instance_code(instance_code)
        with source_operation_lease(self.cfg):
            migration_database._provider(self.cfg, os_catalog_sha256)
            reservation = {**self._binding(canonical_uid=uid), "instance_code": code, "os_catalog_sha256": os_catalog_sha256}
            path = self.directory / "participant.json"
            if path.exists() and _read(path) != reservation:
                raise MigrationRelayError("migration_participant_reservation_changed")
            native = adopt_mcc_instance_identity(
                self.cfg, root=self.expected_root, domain=self.expected_domain, expected_legacy_uid=self.instance_uid,
                instance_uid=uid, instance_code=code, operation_id=self.migration_id,
            )
            if native.get("status") != "ok":
                raise MigrationRelayError(native.get("reason") or "migration_source_identity_binding_failed")
            self._reserve(reservation)
        return native

    def preflight_target(self, *, domains: list[str], instance_code: str, runtime: str, runtime_adapter: str,
                         install_type: str, image_ref: str, php_minor: str, target_db_name: str,
                         target_db_user: str, os_catalog_sha256: str) -> dict:
        if self.role != "target" or not domains or domains[0] != self.expected_domain:
            raise MigrationRelayError("migration_participant_binding_invalid")
        validate_instance_code(instance_code)
        if any(not isinstance(domain, str) or not _DOMAIN.fullmatch(domain) for domain in domains):
            raise MigrationRelayError("migration_target_domains_invalid")
        target = Path(self.expected_root)
        binding = target_operation_binding(operation_id=self.migration_id, target=target, domains=domains,
                                           instance_uid=self.instance_uid, instance_code=instance_code,
                                           target_db_name=target_db_name, target_db_user=target_db_user)
        if target == instance_migrate.MIGRATION_ROOT or not target.is_relative_to(instance_migrate.MIGRATION_ROOT):
            raise MigrationRelayError("migration_target_root_invalid")
        with source_operation_lease(self.cfg):
            migration_database._provider(self.cfg, os_catalog_sha256)
            native = instance_migrate.preflight_target_relay(
                target_root=self.expected_root, target_db_name=target_db_name, domains_json=json.dumps(domains),
                instance_uid=self.instance_uid, instance_code=instance_code, runtime=runtime,
                runtime_adapter=runtime_adapter, install_type=install_type, image_ref=image_ref,
            )
            if native.get("ok") is not True:
                return native
            if not runtime_adapter:
                from mcd_agent.nginx_external import prepare_registered_vhost

                prepare_registered_vhost(self.cfg, "write_nginx_vhost", {
                    "root": self.expected_root, "domains": domains, "php_version": php_minor,
                }, self.registration)
            self._reserve({**self._binding(), "target": binding, "os_catalog_sha256": os_catalog_sha256,
                           "runtime": runtime, "runtime_adapter": runtime_adapter, "install_type": install_type,
                           "image_ref": image_ref, "php_minor": php_minor})
        return native

    def preflight_target_database(self) -> dict:
        if self.role != "target":
            raise MigrationRelayError("migration_participant_role_invalid")
        with source_operation_lease(self.cfg):
            record = self._reservation()
            native = migration_database.target_import_preflight(self.cfg, record["os_catalog_sha256"])
            _write(self.directory / "import-profile.json", native)
        return native

    def receive_files(self) -> tuple[dict, dict]:
        if self.role != "target":
            raise MigrationRelayError("migration_participant_role_invalid")
        with source_operation_lease(self.cfg):
            record = self._reservation()
            relay = MigrationRelay(self.registration, self.migration_id, "files")
            stream, native = relay.receive_instance_files(self.directory, record["target"])
            _write(self.directory / "target-files.json",
                   {"binding": self._binding(), "stream": stream, "native_receipt": native})
            return stream, native

    def import_database(self) -> tuple[dict, dict]:
        if self.role != "target":
            raise MigrationRelayError("migration_participant_role_invalid")
        with source_operation_lease(self.cfg):
            record = self._reservation()
            if _read(self.directory / "target-files.json").get("binding") != self._binding():
                raise MigrationRelayError("migration_target_files_required")
            profile = _read(self.directory / "import-profile.json")
            relay = MigrationRelay(self.registration, self.migration_id, "database")
            stream, native = migration_database.import_instance_database(
                self.cfg, relay, self.directory, record["os_catalog_sha256"], record["target"], profile,
                local_password=self._target_password(),
            )
            _write(self.directory / "target-imported.json",
                   {"binding": self._binding(), "stream": stream, "native_receipt": native})
            return stream, native

    def prepare_target(self) -> dict:
        if self.role != "target":
            raise MigrationRelayError("migration_participant_role_invalid")
        with source_operation_lease(self.cfg):
            record = self._reservation()
            if _read(self.directory / "target-imported.json").get("binding") != self._binding():
                raise MigrationRelayError("migration_target_import_required")
            target = record["target"]
            native = instance_migrate.finalize_target_relay(
                self.cfg, target_root=self.expected_root, target_db_name=target["target_db_name"],
                target_db_user=target["target_db_user"], target_db_password=self._target_password(),
                domains_json=json.dumps(target["domains"]), php_version=record["php_minor"],
                runtime=record["runtime"], runtime_adapter=record["runtime_adapter"],
                image_ref=record["image_ref"], install_type=record["install_type"],
                instance_uid=self.instance_uid, instance_code=target["instance_code"],
                registered_nginx_prepared=not bool(record["runtime_adapter"]),
            )
            if native.get("ok") is not True:
                return native
            _write(self.directory / "target-prepared.json", {"binding": self._binding(), "native_receipt": native})
            return native

    def issue_target_certificate(self) -> dict:
        if self.role != "target":
            raise MigrationRelayError("migration_participant_role_invalid")
        with source_operation_lease(self.cfg):
            record = self._reservation()
            if _read(self.directory / "target-prepared.json").get("binding") != self._binding():
                raise MigrationRelayError("migration_target_preparation_required")
            target = record["target"]
            native = self._os_phase(record, "target-issue-certificate",
                                    schema="mcd-instance-migration-certificate-receipt-v1", phase="target_tls_verified",
                                    domains=target["domains"], root_field="target_root", instance_code=target["instance_code"])
            _write(self.directory / "target-tls.json", {"binding": self._binding(), "native_receipt": native})
            return native

    def cleanup_target(self) -> dict:
        if self.role != "target":
            raise MigrationRelayError("migration_participant_role_invalid")
        with source_operation_lease(self.cfg):
            record = self._reservation()
            target = record["target"]
            native = self._os_phase(
                record, "target-cleanup", schema="mcd-instance-migration-target-cleanup-v1", phase="target_cleaned",
                domains=target["domains"], root_field="target_root", instance_code=target["instance_code"],
                extra=("--target-db-name", target["target_db_name"], "--target-db-user", target["target_db_user"]),
            )
            if native.get("run_id") != self.migration_id:
                raise MigrationRelayError("migration_native_target_receipt_binding_changed")
            _write(self.directory / "target-cleaned.json", {"binding": self._binding(), "native_receipt": native})
            return native

    def cleanup_staging(self) -> dict:
        if self.role != "target":
            raise MigrationRelayError("migration_participant_role_invalid")
        with source_operation_lease(self.cfg):
            record = self._reservation()
            proofs = ("target-cleaned.json", "target-tls.json")
            if not any((self.directory / name).is_file()
                       and _read(self.directory / name).get("binding") == self._binding() for name in proofs):
                raise MigrationRelayError("migration_target_staging_retirement_unverified")
            provider = migration_database._provider(self.cfg, record["os_catalog_sha256"])
            native = migration_database._native_receipt(
                provider, "target-staging-cleanup", "--migration-id", self.migration_id,
                schema="mcc-instance-migration-target-staging-cleanup-v1", status="succeeded", timeout_sec=120,
            )
            if native.get("migration_id") != self.migration_id:
                raise MigrationRelayError("migration_native_target_receipt_binding_changed")
            for name in (f"{self.migration_id}.target-files.tar.gz", f"{self.migration_id}.target-database.tar",
                         "target-db-secret.json"):
                (self.directory / name).unlink(missing_ok=True)
            return native

    def cleanup_archive(self) -> dict:
        if self.role != "target":
            raise MigrationRelayError("migration_participant_role_invalid")
        self._reservation()
        receipt = _read(self.directory / "target-files.json")
        if (receipt.get("binding") != self._binding()
                or receipt["native_receipt"].get("target_archive_root")):
            raise MigrationRelayError("migration_target_archive_cleanup_requires_review")
        return {"schema": "mcc-instance-migration-target-archive-cleanup-v1", "status": "succeeded",
                "target_root": self.expected_root, "removed": False}

    def rescan(self) -> dict:
        with source_operation_lease(self.cfg):
            self._reservation()
            target = self.role == "target"
            with InstanceInventory(self.cfg.state_db_path) as inventory:
                if target:
                    proof = _read(self.directory / "target-tls.json")
                    marker = verified_migration_target(self.expected_root)
                    if proof.get("binding") != self._binding() or marker and marker.get("operation_id") != self.migration_id:
                        raise MigrationRelayError("migration_target_tls_verification_required")
                count = inventory.rescan(self.cfg, preserve_manual=True, activate_verified_migrations=target,
                                         verified_migration_root=self.expected_root if target else None)
                if target and not any(inst.instance_uid == self.instance_uid and inst.root == self.expected_root
                                      for inst in inventory.list_instances()):
                    raise MigrationRelayError("migration_target_inventory_verification_failed")
            return {"status": "succeeded", "instance_uid": self.instance_uid, "root": self.expected_root, "instances": count}

    def write_fallback(self, completion: dict) -> dict:
        fields = {"peer_host", "peer_root", "local_host", "canonical_domain", "install_type", "instance_code",
                  "migration_receipt_revision", "migration_receipt_digest"}
        if (not isinstance(completion, dict) or set(completion) != fields
                or any(not isinstance(value, str) or not value for value in completion.values())
                or completion["migration_receipt_revision"] != self.migration_id
                or not re.fullmatch(r"sha256:[0-9a-f]{64}", completion["migration_receipt_digest"])):
            raise MigrationRelayError("migration_fallback_completion_invalid")
        with source_operation_lease(self.cfg):
            record = self._reservation()
            source = self.role == "source"
            proof = _read(self.directory / ("source-finalize.json" if source else "target-tls.json"))
            instance_code = record["instance_code"] if source else record["target"]["instance_code"]
            if (proof.get("binding") != self._binding() or completion["instance_code"] != instance_code
                    or completion["local_host"] != instance_migrate._local_migration_host(self.cfg)):
                raise MigrationRelayError("migration_fallback_completion_binding_changed")
            target_root = Path(self.expected_root)
            install = instance_migrate._instance_at_root(self.cfg, target_root)
            return write_fallback(
                canonical_domain=completion["canonical_domain"], instance_uid=self.instance_uid,
                instance_code=instance_code, application_root=str(instance_migrate._fallback_application_root(target_root)),
                install_type=completion["install_type"], local_host=completion["local_host"], local_root=self.expected_root,
                active_host=completion["peer_host"] if source else completion["local_host"],
                active_root=completion["peer_root"] if source else self.expected_root,
                role="migration_artifact" if source else "active",
                runtime_user=instance_migrate._migration_runtime_user(self.cfg, install),
                migration_receipt_revision=self.migration_id, migration_receipt_digest=completion["migration_receipt_digest"],
            )

    def _target_password(self) -> str:
        """Reuse the local inventory secret store across database import and target preparation."""
        state = Path(self.cfg.state_db_path).resolve().parent
        secrets_store = SecretStore(key_path=str(state / "inventory-secrets.key"), create_if_missing=False)
        path = self.directory / "target-db-secret.json"
        try:
            value = _read(path)
        except FileNotFoundError:
            value = {"sealed": secrets_store.encrypt(secrets.token_urlsafe(24)), **self._binding()}
            _write(path, value)
        if any(value.get(key) != expected for key, expected in self._binding().items()):
            raise MigrationRelayError("migration_target_secret_binding_changed")
        return secrets_store.decrypt(value["sealed"])

    def publish(self, stream: str) -> dict:
        if self.role != "source":
            raise MigrationRelayError("migration_participant_role_invalid")
        with source_operation_lease(self.cfg):
            record = self._reservation()
            self._active_source()
            # The orchestration phase records successful native quiesce before enabling exports.
            quiesce = _read(self.directory / "source-quiesce.json")
            if quiesce.get("binding") != self._binding() or quiesce.get("status") != "succeeded":
                raise MigrationRelayError("migration_source_quiesce_required")
            relay = MigrationRelay(self.registration, self.migration_id, stream)
            scope = {"instance_uid": self.instance_uid, "expected_root": self.expected_root,
                     "expected_domain": self.expected_domain}
            if stream == "files":
                return relay.publish_instance_files(self.cfg, self.directory, **scope)
            return migration_database.publish_instance_database(
                self.cfg, relay, self.directory, record["os_catalog_sha256"], **scope,
            )
