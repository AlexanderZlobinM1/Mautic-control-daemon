from __future__ import annotations

import hashlib
import io
import json
import sqlite3
import tarfile
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from mcd_agent import upgrade_skeleton
from mcd_agent.mautic_upgrade_runtime import operation_key


def _sha(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _fixture(tmp_path: Path) -> tuple[Path, dict]:
    artifact = tmp_path / "skeleton.tar.gz"
    artifact.write_bytes(b"skeleton-bytes")
    manifest = tmp_path / "skeleton-manifest.json"
    manifest.write_text(json.dumps({
        "schema": "mcd-mautic-upgrade-skeleton-manifest-v1",
        "target_version": "7.2.4",
        "install_type": "composer",
        "php_minor": "8.4",
        "file_set_sha256": "sha256:" + "c" * 64,
    }, sort_keys=True), encoding="utf-8")
    value = {
        "schema": upgrade_skeleton.DESCRIPTOR_SCHEMA,
        "skeleton_id": "skeleton-724-84",
        "instance_uid": "fixture-instance",
        "run_id": "upgrade-run-1",
        "application_root": str(tmp_path / "app"),
        "target_version": "7.2.4",
        "install_type": "composer",
        "php_minor": "8.4",
        "approved_plan_sha256": "sha256:" + "a" * 64,
        "catalog_sha256": "sha256:" + "b" * 64,
        "composer_lock_sha256": "sha256:" + "d" * 64,
        "patch_bindings": {
            "patched": [{"id": "M7-FIXTURE-PATCH", "payload_sha256": "sha256:" + "e" * 64, "status": "patched"}],
            "deferred": [{"id": "M7-DEFERRED-PATCH", "phases": ["before_doctrine_migrations"]}],
        },
        "artifact": {"path": str(artifact), "sha256": _sha(artifact.read_bytes()), "size_bytes": artifact.stat().st_size},
        "manifest": {"path": str(manifest), "sha256": _sha(manifest.read_bytes()), "size_bytes": manifest.stat().st_size,
                     "file_set_sha256": "sha256:" + "c" * 64},
    }
    descriptor = tmp_path / "descriptor.json"
    descriptor.write_text(json.dumps(value, sort_keys=True), encoding="utf-8")
    return descriptor, value


def test_descriptor_verifies_exact_artifact_manifest_and_php(tmp_path):
    descriptor, value = _fixture(tmp_path)
    loaded = upgrade_skeleton.load_descriptor(
        str(descriptor), expected_sha256=_sha(descriptor.read_bytes()), observed_php_minor="8.4")
    assert loaded["skeleton_id"] == value["skeleton_id"]
    assert loaded["artifact"]["sha256"] == value["artifact"]["sha256"]
    assert loaded["manifest"]["file_set_sha256"] == "sha256:" + "c" * 64
    assert loaded["patch_bindings"]["deferred"][0]["id"] == "M7-DEFERRED-PATCH"


def test_descriptor_rejects_observed_php_mismatch(tmp_path):
    descriptor, _value = _fixture(tmp_path)
    with pytest.raises(upgrade_skeleton.UpgradeSkeletonError, match="php_minor_mismatch"):
        upgrade_skeleton.load_descriptor(str(descriptor), observed_php_minor="8.3")


def test_bind_descriptor_updates_existing_active_run_intent(tmp_path):
    descriptor, value = _fixture(tmp_path)
    state = tmp_path / "state.db"
    conn = sqlite3.connect(state)
    try:
        conn.execute("CREATE TABLE runtime_sync(key TEXT PRIMARY KEY, payload_json TEXT, updated_at REAL)")
        conn.execute("INSERT INTO runtime_sync VALUES(?,?,0)", (
            operation_key("upgrade-run-1"),
            json.dumps({"phase": "started", "operation_id": "upgrade-run-1", "instance_uid": "fixture-instance"}),
        ))
        conn.commit()
    finally:
        conn.close()
    cfg = SimpleNamespace(state_db_path=str(state))
    with patch("mcd_agent.mautic_upgrade_runtime.active_context", return_value={
        "root": value["application_root"], "target_version": "7.2.4",
    }):
        receipt = upgrade_skeleton.bind_descriptor(
            cfg, instance_uid="fixture-instance", run_id="upgrade-run-1",
            descriptor_path=str(descriptor), descriptor_sha256=_sha(descriptor.read_bytes()), observed_php_minor="8.4")
    assert receipt["status"] == "verified"
    assert receipt["approved_plan_sha256"] == value["approved_plan_sha256"]
    row = sqlite3.connect(state).execute("SELECT payload_json FROM runtime_sync WHERE key=?", (operation_key("upgrade-run-1"),)).fetchone()
    assert json.loads(row[0])["upgrade_skeleton"]["skeleton_id"] == "skeleton-724-84"


class _Response:
    def __init__(self, body: bytes):
        self.body = body
        self.offset = 0

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, size=-1):
        if size < 0:
            size = len(self.body) - self.offset
        chunk = self.body[self.offset:self.offset + size]
        self.offset += len(chunk)
        return chunk


def _remote_metadata(artifact: bytes) -> dict:
    digest = hashlib.sha256(artifact).hexdigest()
    return {
        "name": "mautic-7.2.4-php8.4-composer",
        "artifact_id": "mautic-7.2.4-php8.4-composer",
        "component_kind": "composer",
        "mautic_version": "7.2.4",
        "build_php": "8.4",
        "runtime_php": "8.4",
        "runtime_match": "exact_build_php_minor",
        "ready": True,
        "webroot": "docroot",
        "compatibility": {
            "mautic_version": "7.2.4", "build_php": "8.4", "runtime_php": "8.4",
            "runtime_match": "exact_build_php_minor", "composer_lock_sha256": "d" * 64,
        },
        "artifact": {
            "kind": "mautic-skeleton", "revision": digest, "sha256": digest,
            "media_type": "application/gzip", "size_bytes": len(artifact),
            "download_url": f"https://mcc.example/api/v1/agent/mautic-skeletons/7.2.4/8.4/artifact/{digest}",
        },
        "patch_catalog_revision": "catalog-1",
        "patch_catalog_sha256": "b" * 64,
        "patches": [{"id": "M7-FIXTURE-PATCH", "payload_sha256": "e" * 64, "status": "applied"}],
        # A file patch may be baked into the archive while its DB phase is
        # still deferred; the two projections intentionally share the ID.
        "deferred_runtime_patches": [{"id": "M7-FIXTURE-PATCH", "phases": ["before_doctrine_migrations", "before_cache_warmup"]}],
    }


def _remote_archive() -> bytes:
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        for name, body in (("app/bootstrap.php", b"bootstrap"), ("vendor/autoload.php", b"autoload")):
            info = tarfile.TarInfo(name)
            info.size = len(body)
            archive.addfile(info, io.BytesIO(body))
        link = tarfile.TarInfo("docroot/autoload.php")
        link.type = tarfile.SYMTYPE
        link.linkname = "../vendor/autoload.php"
        archive.addfile(link)
    return output.getvalue()


def test_fetch_skeleton_uses_existing_transport_and_reuses_verified_cache(tmp_path):
    state = tmp_path / "state.db"
    conn = sqlite3.connect(state)
    try:
        conn.execute("CREATE TABLE runtime_sync(key TEXT PRIMARY KEY, payload_json TEXT, updated_at REAL)")
        conn.execute("INSERT INTO runtime_sync VALUES(?,?,0)", (
            operation_key("upgrade-run-1"),
            json.dumps({"phase": "started", "operation_id": "upgrade-run-1", "instance_uid": "fixture-instance"}),
        ))
        conn.commit()
    finally:
        conn.close()
    artifact = _remote_archive()
    metadata = json.dumps(_remote_metadata(artifact)).encode()
    calls = []

    def opener(req, timeout):
        calls.append((req.full_url, timeout))
        if req.full_url.endswith("/8.4"):
            return _Response(metadata)
        if "/artifact/" in req.full_url:
            return _Response(artifact)
        raise AssertionError(req.full_url)

    cfg = SimpleNamespace(state_db_path=str(state), mcc_url="https://mcc.example", mcc_token="secret",
                          custom_cache_dir=str(tmp_path / "cache"))
    catalog = {"revision": "catalog-1", "sha256": "b" * 64, "records": [{
        "id": "M7-FIXTURE-PATCH", "enabled": True, "status": "active",
        "install_types": ["composer"], "affected_ranges": ["7.2.x"],
        "execution_kind": "git_patch_v1", "phases": ["before_doctrine_migrations", "before_cache_warmup"],
        "phase_order": 1, "depends_on": [], "conflicts_with": [],
        "doctrine_migrations": [{"fqcn": "Mautic\\Migrations\\Version20260101000000",
                                 "source_path": "app/migrations/Version20260101000000.php"}],
        "payload": "", "patch_sha256": hashlib.sha256(b"").hexdigest(), "patch_path": "fixture.patch",
    }]}
    with patch("mcd_agent.mautic_upgrade_runtime.active_context", return_value={
        "root": str(tmp_path / "app"), "target_version": "7.2.4",
    }), patch("mcd_agent.mautic_patch_public_catalog.fetch_catalog", return_value=catalog):
        first = upgrade_skeleton.fetch_skeleton(
            cfg, target_version="7.2.4", php_minor="8.4", instance_uid="fixture-instance",
            run_id="upgrade-run-1", application_root=str(tmp_path / "app"), opener=opener,
        )
    assert first["status"] == "prepared"
    assert first["artifact_downloaded"] is True
    assert Path(first["artifact"]["path"]).read_bytes() == artifact
    assert len(calls) == 2
    assert first["patch_bindings"]["patched"][0]["id"] == first["patch_bindings"]["deferred"][0]["id"]
    assert first["deferred_database_plan"]["phase_records"] == {"before_doctrine_migrations": ["M7-FIXTURE-PATCH"]}
    assert first["deferred_database_plan"]["migrations"][0]["fqcn"] == "Mautic\\Migrations\\Version20260101000000"
    assert len(first["manifest_sha256"]) == 64
    assert len(first["file_set_sha256"]) == 64
    assert first["file_count"] == 3

    calls.clear()
    with patch("mcd_agent.mautic_upgrade_runtime.active_context", return_value={
        "root": str(tmp_path / "app"), "target_version": "7.2.4",
    }), patch("mcd_agent.mautic_patch_public_catalog.fetch_catalog", return_value=catalog):
        second = upgrade_skeleton.fetch_skeleton(
            cfg, target_version="7.2.4", php_minor="8.4", instance_uid="fixture-instance",
            run_id="upgrade-run-1", application_root=str(tmp_path / "app"), opener=opener,
        )
    assert second["artifact_downloaded"] is False
    assert len(calls) == 1
    saved = json.loads(sqlite3.connect(state).execute(
        "SELECT payload_json FROM runtime_sync WHERE key=?", (operation_key("upgrade-run-1"),)).fetchone()[0])
    assert saved["upgrade_skeleton"]["catalog_revision"] == "catalog-1"


def test_skeleton_metadata_rejects_artifact_url_from_another_origin():
    artifact = b"archive"
    metadata = _remote_metadata(artifact)
    metadata["artifact"]["download_url"] = metadata["artifact"]["download_url"].replace("mcc.example", "evil.example")
    with pytest.raises(upgrade_skeleton.UpgradeSkeletonError, match="artifact_invalid"):
        upgrade_skeleton.validate_skeleton_metadata(
            metadata, target="7.2.4", php_minor="8.4",
            metadata_url="https://mcc.example/api/v1/agent/mautic-skeletons/7.2.4/8.4",
        )


def test_core_receipt_must_match_prepared_skeleton_authority():
    skeleton = {
        "status": "prepared", "instance_uid": "fixture-instance", "run_id": "upgrade-run-1",
        "application_root": "/var/www/fixture", "target_version": "7.2.4",
        "artifact": {"sha256": "a" * 64}, "catalog_sha256": "b" * 64,
        "composer_lock_sha256": "c" * 64, "manifest_sha256": "d" * 64,
        "file_set_sha256": "e" * 64,
    }
    core = {
        "schema": upgrade_skeleton.CORE_RECEIPT_SCHEMA, "status": "success",
        "instance_uid": "fixture-instance", "run_id": "upgrade-run-1",
        "application_root": "/var/www/fixture", "source_version": "7.2.3",
        "target_version": "7.2.4", "artifact_sha256": "sha256:" + "a" * 64,
        "manifest_sha256": "sha256:" + "d" * 64, "file_set_sha256": "sha256:" + "e" * 64,
        "activation_receipt_sha256": "sha256:" + "f" * 64,
        "catalog_sha256": "sha256:" + "b" * 64,
        "composer_lock_sha256": "sha256:" + "c" * 64,
    }
    normalized = upgrade_skeleton.core_receipt(core)
    upgrade_skeleton.validate_core_receipt_against_skeleton(normalized, skeleton)
    bad = dict(normalized, catalog_sha256="sha256:" + "9" * 64)
    with pytest.raises(upgrade_skeleton.UpgradeSkeletonError, match="binding_mismatch"):
        upgrade_skeleton.validate_core_receipt_against_skeleton(bad, skeleton)


def test_deferred_phase_projection_is_authoritative_and_single_phase():
    skeleton = {
        "status": "prepared", "target_version": "7.2.4", "catalog_sha256": "b" * 64,
        "patch_bindings": {"deferred": [{"id": "M7-DEFERRED-PATCH", "phases": [
            "post_source_install", "before_doctrine_migrations"]}]},
        "deferred_database_plan": {
            "schema": "mcd-mautic-upgrade-deferred-db-plan-v1", "target_version": "7.2.4",
            "catalog_sha256": "b" * 64, "records": [{"id": "M7-DEFERRED-PATCH", "phase": "post_source_install", "migrations": []}],
            "phase_records": {"post_source_install": ["M7-DEFERRED-PATCH"]}, "migrations": [],
        },
    }
    assert upgrade_skeleton.deferred_phase_record_ids(skeleton, phase="post_source_install") == ["M7-DEFERRED-PATCH"]
    assert upgrade_skeleton.deferred_phase_record_ids(skeleton, phase="before_doctrine_migrations") == []
