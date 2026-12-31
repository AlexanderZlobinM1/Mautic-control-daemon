"""Invoke the selected migration MyDumper provider through the existing relay."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

from mcd_agent.mautic_local_context import load_cached_install
from mcd_agent import scenario_sync
from mcd_agent.migration_relay import MigrationRelay, MigrationRelayError, _check_private_staging, _private_file

SCENARIO = "mcc-instance-migration-os-wrapper"
DB_PROVIDER_REVISION = "1.0.13"
DB_OPERATIONS = {"source-database", "target-import-preflight", "target-import-database"}
PREFLIGHT_RECEIPT = "mcc-instance-migration-target-import-preflight-v1"
IMPORT_RECEIPT = "mcc-instance-migration-mydumper-import-receipt-v1"
MAX_RECEIPT_BYTES = 64 * 1024
DIGEST = re.compile(r"[0-9a-f]{64}")
DATABASE = re.compile(r"[A-Za-z0-9_]{1,128}")


def _provider(config, expected_catalog_sha256: str) -> Path:
    if not DIGEST.fullmatch(expected_catalog_sha256):
        raise MigrationRelayError("migration_database_catalog_pin_invalid")
    selected = scenario_sync.local_scenario(config, SCENARIO)
    if not selected or (selected["version"] != DB_PROVIDER_REVISION
                        and not DB_OPERATIONS <= scenario_sync.migration_provider_operations(config)):
        raise MigrationRelayError("migration_database_provider_unavailable")
    pin = selected["pin"]
    catalog = pin.get("scenario_catalog_integrity") or {}
    if catalog.get("sha256", "").removeprefix("sha256:") != expected_catalog_sha256:
        raise MigrationRelayError("migration_database_catalog_pin_mismatch")
    # local_scenario has checked the exact active closure and entrypoint bytes.
    return Path(selected["path"])


def _run(provider: Path, operation: str, *argv: str, stdout, stdin=subprocess.DEVNULL,
         password: str | None = None, timeout_sec: float) -> None:
    env = os.environ.copy()
    env.pop("MCC_MIGRATION_DB_PASSWORD_B64", None)
    env["MCC_SCENARIO_BUNDLE_DIR"] = str(provider.parent / "bundle")
    if password is not None:
        env["MCC_MIGRATION_DB_PASSWORD_B64"] = base64.b64encode(password.encode()).decode("ascii")
    try:
        completed = subprocess.run(
            ["/bin/sh", str(provider), "--operation", operation, *argv], env=env,
            stdin=stdin, stdout=stdout, stderr=subprocess.DEVNULL, timeout=timeout_sec, check=False,
        )
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        raise MigrationRelayError("migration_database_provider_unavailable") from exc
    if completed.returncode:
        raise MigrationRelayError("migration_database_provider_failed")


def _native_receipt(provider: Path, operation: str, *argv: str, schema: str, status: str | None = None, **kwargs) -> dict:
    with tempfile.TemporaryFile() as output:
        _run(provider, operation, *argv, stdout=output, **kwargs)
        output.seek(0)
        data = output.read(MAX_RECEIPT_BYTES + 1)
    if len(data) > MAX_RECEIPT_BYTES:
        raise MigrationRelayError("migration_database_provider_receipt_invalid")
    try:
        value = json.loads(data)
    except (ValueError, RecursionError):
        raise MigrationRelayError("migration_database_provider_receipt_invalid") from None
    if not isinstance(value, dict) or value.get("schema") != schema or status is not None and value.get("status") != status:
        raise MigrationRelayError("migration_database_provider_receipt_invalid")
    return value


def target_import_preflight(config, expected_catalog_sha256: str) -> dict:
    provider = _provider(config, expected_catalog_sha256)
    value = _native_receipt(provider, "target-import-preflight", schema=PREFLIGHT_RECEIPT,
                            status="ready", timeout_sec=120)
    threads, transaction = value.get("threads"), value.get("queries_per_transaction")
    if (type(threads) is not int or threads < 2 or type(transaction) is not int or transaction < 1
            or value.get("read_only") is not False or value.get("selection") != "cpu_and_connection_headroom"):
        raise MigrationRelayError("migration_database_import_profile_invalid")
    return value


def publish_instance_database(config, relay: MigrationRelay, staging: Path, expected_catalog_sha256: str,
                              *, instance_uid: str, expected_root: str, expected_domain: str) -> dict:
    provider = _provider(config, expected_catalog_sha256)
    install = load_cached_install(config, instance_uid=instance_uid)
    if (relay.stream != "database" or install.instance_uid != instance_uid
            or install.root != expected_root or install.primary_domain != expected_domain
            or not install.db or not DATABASE.fullmatch(install.db.name)):
        raise MigrationRelayError("migration_database_source_binding_changed")

    def export(spool):
        _run(provider, "source-database",
             "--migration-id", relay.migration_id, "--source-root", install.root,
             "--source-db-name", install.db.name, stdout=spool, timeout_sec=relay.time_left())

    return relay.publish_export(staging, export)


def import_instance_database(config, relay: MigrationRelay, staging: Path, expected_catalog_sha256: str,
                             target_binding: dict, import_profile: dict, *, local_password: str) -> tuple[dict, dict]:
    provider = _provider(config, expected_catalog_sha256)
    _check_private_staging(staging)
    if (relay.stream != "database" or target_binding["operation_id"] != relay.migration_id or not local_password):
        raise MigrationRelayError("migration_database_target_binding_changed")
    threads, transaction = import_profile.get("threads"), import_profile.get("queries_per_transaction")
    if (type(threads) is not int or threads < 2 or type(transaction) is not int or transaction < 1
            or import_profile.get("schema") != PREFLIGHT_RECEIPT or import_profile.get("status") != "ready"):
        raise MigrationRelayError("migration_database_import_profile_invalid")
    archive = staging / f"{relay.migration_id}.target-database.tar"
    stream = relay.receive(archive)
    with _private_file(archive, os.O_RDONLY, "rb") as file:
        native = _native_receipt(
            provider, "target-import-database", "--migration-id", relay.migration_id,
            "--target-db-name", target_binding["target_db_name"], "--target-db-user", target_binding["target_db_user"],
            "--target-root", target_binding["target_root"], "--instance-uid", target_binding["instance_uid"],
            "--instance-code", target_binding["instance_code"], "--domains", json.dumps(target_binding["domains"]),
            "--threads", str(threads), "--queries-per-transaction", str(transaction),
            schema=IMPORT_RECEIPT, status="succeeded", stdin=file, password=local_password, timeout_sec=relay.time_left(),
        )
    if (native.get("format") != "mydumper" or native.get("package_sha256") != "sha256:" + stream["sha256"]
            or native.get("target_database") != target_binding["target_db_name"]
            or native.get("threads") != threads or native.get("queries_per_transaction") != transaction):
        raise MigrationRelayError("migration_database_provider_receipt_binding_changed")
    return stream, native
