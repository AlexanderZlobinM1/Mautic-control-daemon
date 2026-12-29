import hashlib
import importlib.util
import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from mcd_agent.api import APICredentialStore
from mcd_agent.enrollment import EnrollmentResult


def _tool(filename):
    path = Path(__file__).parents[1] / "tools" / filename
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_registered_catalog_checks_binding_and_passes_exact_verified_archive_to_bridge(tmp_path, monkeypatch):
    updater = _tool("mcd_runtime_updater.py")
    bridge = _tool("mcd_runtime_bootstrap.py")
    (tmp_path / "runtime").mkdir()
    (tmp_path / "runtime" / bridge.MANIFEST_NAME).write_text('{"version":"1.8.0"}')
    (tmp_path / "etc").mkdir()
    (tmp_path / "etc" / "mcd.toml").write_text('[runtime]\nmcd_auto_update_enabled=true\nmcd_update_policy="approved"\n')
    token = "fixture-catalog-credential"
    origin = "https://mcc.fixture.example"
    credential_store = APICredentialStore(tmp_path / "var" / "mcd-api-auth.db")
    credential_store.install_registration(EnrollmentResult(
        "reg", "host", "agent", 2, "https://own-00001.mcd-mcc.link/api/v1/agent", "enrolled",
        origin, "fixture-state-credential", token,
    ), "fixture-api-credential")
    credential_store.close()
    blob = b"exact pinned archive fixture"
    archive_sha = hashlib.sha256(blob).hexdigest()
    url = f"{origin}{updater._PREFIX}/artifacts/{archive_sha}/mcd-agent-1.8.1.tar.gz"
    response = {
        "schema": "mcc-mcd-runtime-catalog-v1", "status": "update_available", "current_version": "1.8.0",
        "policy": "approved", "target_version": "1.8.1", "host_uid": "host", "agent_id": "agent", "generation": 2,
        "artifact": {"package_url": url, "sha256": archive_sha, "manifest_sha256": "d" * 64, "size_bytes": len(blob)},
    }
    calls = []

    def open_request(req, timeout):
        assert req.headers["Authorization"] == f"Bearer {token}"
        assert req.get_header("User-agent") == "mcd-agent/1.8.0 corporate-managed/1.0"
        calls.append(req.full_url)
        if req.get_method() == "POST":
            assert json.loads(req.data) == {
                "schema": "mcd-runtime-catalog-request-v1", "host_uid": "host", "agent_id": "agent",
                "generation": 2, "current_version": "1.8.0",
            }
            return io.BytesIO(json.dumps(response).encode())
        return io.BytesIO(blob)

    def activate(args):
        assert args.expected_archive_sha256 == archive_sha
        assert args.expected_manifest_sha256 == "d" * 64
        assert args.expected_target == "1.8.1"
        assert args.durable_recovery and args.companion_service == "mcd-api"
        assert Path(args.archive).read_bytes() == blob
        return {"target": args.expected_target, "receipt": "fixture-receipt"}

    monkeypatch.setattr(bridge, "bridge", activate)
    opener = SimpleNamespace(open=open_request)
    assert updater.run(tmp_path, bridge, opener)["status"] == "updated"
    assert calls == [origin + updater._PREFIX, url]
    # The Ubuntu 22.04 system Python has no hashlib.file_digest.
    monkeypatch.delattr(updater.hashlib, "file_digest", raising=False)
    assert updater.run(tmp_path, bridge, opener)["status"] == "updated"
    assert calls[-1] == origin + updater._PREFIX and calls.count(url) == 1

    response["artifact"]["package_url"] = "https://other.example/" + archive_sha
    with pytest.raises(updater.CatalogError, match="runtime_catalog_artifact_url_invalid"):
        updater.run(tmp_path, bridge, opener)
    assert calls[-1] == origin + updater._PREFIX

    response["artifact"]["package_url"] = url

    def active_backup(_args):
        raise bridge.BackupInProgress("provider lease held")

    monkeypatch.setattr(bridge, "bridge", active_backup)
    assert updater.run(tmp_path, bridge, opener) == {
        "status": "deferred", "reason": "backup_in_progress", "version": "1.8.0",
    }


def test_standalone_updater_honors_disabled_policy_without_registration(tmp_path):
    updater = _tool("mcd_runtime_updater.py")
    bridge = SimpleNamespace(_runtime_config_snapshot=lambda _path: {"runtime": {"mcd_auto_update_enabled": False}})
    assert updater.run(tmp_path, bridge, None) == {"status": "disabled"}


def test_apt_owner_uses_local_signed_apt_without_mcc_catalog(tmp_path, monkeypatch):
    updater = _tool("mcd_runtime_updater.py")
    apt = _tool("mcd_runtime_apt.py")
    bridge = _tool("mcd_runtime_bootstrap.py")
    (tmp_path / "etc").mkdir()
    (tmp_path / "runtime").mkdir()
    (tmp_path / "runtime" / bridge.MANIFEST_NAME).write_text('{"version":"1.8.10"}')
    (tmp_path / "etc" / "runtime-update-owner").write_text("apt\n")
    config = tmp_path / "etc" / "mcd.toml"
    config.write_text('[runtime]\nmcd_update_policy="approved"\n')
    registration = {"host_uid": "fixture", "agent_id": "agent", "generation": 2,
                    "mcc_origin": "https://mcc.fixture.example", "catalog_credential": "fixture"}
    monkeypatch.setattr(updater, "_load_tool", lambda _: apt)
    monkeypatch.setattr(updater, "_catalog_request", lambda *args: pytest.fail("APT cannot request an MCC release"))
    monkeypatch.setattr(updater, "_read_registration", lambda _: pytest.fail("APT timer does not require credentials"))
    calls = []

    def update_now(root, native_bridge, current):
        assert (root, current) == (tmp_path, "1.8.10")
        assert native_bridge is bridge
        calls.append(current)
        return {"status": "updated", "version": "1.8.11"}

    monkeypatch.setattr(apt, "update_now", update_now)
    assert updater.run(tmp_path, bridge, None) == {
        "status": "disabled", "reason": "runtime_managed_by_unattended_upgrades",
    }
    assert calls == []
    config.write_text('[runtime]\nmcd_auto_update_enabled=false\nmcd_update_policy="approved"\n')
    assert updater.run(tmp_path, bridge, None) == {"status": "disabled"}
    monkeypatch.setattr(updater, "_read_registration", lambda _: registration)
    assert updater.run(tmp_path, bridge, None, generation=2)["version"] == "1.8.11"
    with pytest.raises(updater.CatalogError, match="runtime_catalog_registration_changed"):
        updater.run(tmp_path, bridge, None, generation=1)
    config.write_text('[runtime]\nmcd_update_policy="off"\n')
    assert updater.run(tmp_path, bridge, None, generation=2) == {"status": "disabled"}


def test_standalone_recovery_does_not_open_network_or_require_config(tmp_path, monkeypatch):
    updater = _tool("mcd_runtime_updater.py")
    calls = []

    def forbidden(*_args, **_kwargs):
        pytest.fail("recovery must run from local disk without the runtime or MCC")

    monkeypatch.setattr(updater, "_load_bridge", lambda: SimpleNamespace(main=lambda args: calls.append(args) or 0))
    monkeypatch.setattr(updater.request, "build_opener", forbidden)
    assert updater.main(["--install-dir", str(tmp_path), "--recover-pending"]) == 0
    assert calls == [["--install-dir", str(tmp_path.resolve()), "--recover-pending"]]


def test_immediate_update_runs_the_native_unattended_upgrade(monkeypatch, tmp_path):
    apt = _tool("mcd_runtime_apt.py")
    config = tmp_path / "99-mcd-native-unattended"
    config.touch()
    monkeypatch.setattr(apt, "INSTALL_ROOT", tmp_path)
    monkeypatch.setattr(apt, "NATIVE_CONFIG", config)
    monkeypatch.setattr(apt, "_checked_source", lambda: ("amd64", "noble"))
    monkeypatch.setattr(apt, "_runtime_version", lambda *_: "1.8.9")
    monkeypatch.setattr(apt, "_package_status", lambda: ("installed", "1.8.9"))
    calls = []
    monkeypatch.setattr(apt, "_run", lambda *command, **kwargs: calls.append(command))
    assert apt.update_now(tmp_path, object(), "1.8.9") == {"status": "up_to_date", "version": "1.8.9"}
    assert calls == [("/usr/bin/apt-get", "update"), ("/usr/bin/unattended-upgrade",)]


def test_standalone_adoption_requires_existing_exact_activation_receipt(monkeypatch, tmp_path):
    apt = _tool("mcd_runtime_apt.py")
    unit = tmp_path / "mcd.service"
    unit.touch()
    monkeypatch.setattr(apt, "STANDALONE_UNIT", unit)
    for name in ("etc", "var", "runtime"):
        (tmp_path / name).mkdir()
    manifest = b'{"version":"1.8.8"}'
    archive_sha = "b" * 64
    manifest_sha = hashlib.sha256(manifest).hexdigest()
    (tmp_path / "runtime/mcd-runtime-manifest.json").write_bytes(manifest)
    (tmp_path / "var/runtime-bootstrap-receipt.json").write_text(json.dumps({
        "status": "success", "target": "1.8.8",
        "archive_sha256": archive_sha, "manifest_sha256": manifest_sha,
    }))
    owner = tmp_path / "etc/runtime-update-owner"
    apt._check_standalone(tmp_path, "1.8.8", archive_sha, manifest_sha)
    assert not owner.exists()
    with pytest.raises(apt.AptUpdateError, match="runtime_apt_adoption_receipt_mismatch"):
        apt._check_standalone(tmp_path, "1.8.8", "a" * 64, manifest_sha)
    owner.write_text("apt\n")
    with pytest.raises(apt.AptUpdateError, match="runtime_apt_adoption_not_standalone"):
        apt._check_standalone(tmp_path, "1.8.8", archive_sha, manifest_sha)
