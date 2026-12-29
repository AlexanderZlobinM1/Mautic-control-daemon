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


def test_apt_owner_accepts_only_registered_version_and_leaves_tar_to_https(tmp_path, monkeypatch):
    updater = _tool("mcd_runtime_updater.py")
    apt = _tool("mcd_runtime_apt.py")
    bridge = _tool("mcd_runtime_bootstrap.py")
    (tmp_path / "etc").mkdir()
    (tmp_path / "runtime").mkdir()
    (tmp_path / "runtime" / bridge.MANIFEST_NAME).write_text('{"version":"1.8.4"}')
    (tmp_path / "etc" / "runtime-update-owner").write_text("apt\n")
    config = tmp_path / "etc" / "mcd.toml"
    config.write_text('[runtime]\nmcd_update_policy="approved"\n')
    registration = {"host_uid": "fixture", "agent_id": "agent", "generation": 2,
                    "mcc_origin": "https://mcc.fixture.example", "catalog_credential": "fixture"}
    monkeypatch.setattr(updater, "_read_registration", lambda _: registration)
    monkeypatch.setattr(updater, "_load_tool", lambda _: apt)
    monkeypatch.setattr(updater, "_download", lambda *args: pytest.fail("APT cannot download the MCC tar"))

    requests = []
    calls = []
    reply = {"schema": "mcc-mcd-runtime-catalog-v1", "status": "update_available",
             "current_version": "1.8.4", "target_version": "1.8.5", "transport": "apt",
             "policy": "approved", "host_uid": "fixture", "agent_id": "agent", "generation": 2}

    def open_request(req, timeout):
        requests.append(json.loads(req.data))
        assert req.get_header("Authorization") == "Bearer fixture"
        assert req.get_header("User-agent") == "mcd-agent/1.8.4 corporate-managed/1.0"
        return io.BytesIO(json.dumps(reply).encode())

    def apply(root, native_bridge, cfg, current, target, admitted):
        assert (root, cfg, current, target) == (tmp_path, config, "1.8.4", "1.8.5")
        assert native_bridge is bridge
        assert admitted()
        calls.append(target)
        return {"status": "updated", "version": target}

    monkeypatch.setattr(apt, "apply", apply)
    opener = SimpleNamespace(open=open_request)
    assert updater.run(tmp_path, bridge, opener) == {"status": "updated", "version": "1.8.5", "previous_version": "1.8.4"}
    assert calls == ["1.8.5"]
    assert requests == [requests[0]] * 2
    assert requests[0] == {"schema": "mcd-runtime-catalog-request-v1", "current_version": "1.8.4",
                           "host_uid": "fixture", "agent_id": "agent", "generation": 2, "transport": "apt"}

    reply.pop("transport")
    with pytest.raises(updater.CatalogError, match="runtime_catalog_transport_mismatch"):
        updater.run(tmp_path, bridge, opener)
    config.write_text('[runtime]\nmcd_auto_update_enabled=false\nmcd_update_policy="approved"\n')
    assert updater.run(tmp_path, bridge, None) == {"status": "disabled"}
    config.write_text('[runtime]\nmcd_update_policy="off"\n')
    assert updater.run(tmp_path, bridge, None) == {"status": "disabled"}


def test_standalone_recovery_does_not_open_network_or_require_config(tmp_path, monkeypatch):
    updater = _tool("mcd_runtime_updater.py")
    calls = []

    def forbidden(*_args, **_kwargs):
        pytest.fail("recovery must run from local disk without the runtime or MCC")

    monkeypatch.setattr(updater, "_load_bridge", lambda: SimpleNamespace(main=lambda args: calls.append(args) or 0))
    monkeypatch.setattr(updater.request, "build_opener", forbidden)
    assert updater.main(["--install-dir", str(tmp_path), "--recover-pending"]) == 0
    assert calls == [["--install-dir", str(tmp_path.resolve()), "--recover-pending"]]


@pytest.mark.parametrize("outcome", ["updated", "rolled_back", "backup", "foreign", "withdrawn", "interrupted"])
def test_apt_exact_package_plan_and_recovery(tmp_path, monkeypatch, outcome):
    import contextlib

    apt = _tool("mcd_runtime_apt.py")
    bridge = _tool("mcd_runtime_bootstrap.py")
    cache, install_dir = tmp_path / "apt", tmp_path / "opt"
    monkeypatch.setattr(apt, "CACHE", cache)
    monkeypatch.setattr(apt, "INSTALL_ROOT", install_dir)
    monkeypatch.setattr(apt, "_checked_source", lambda: ("amd64", "noble"))
    monkeypatch.setattr(bridge, "recover_pending_activation", lambda *args: {"status": "idle"})
    (install_dir / "runtime").mkdir(parents=True)
    manifest = install_dir / "runtime" / bridge.MANIFEST_NAME
    manifest.write_text('{"version":"1.8.4"}')
    config = install_dir / "etc" / "mcd.toml"
    state = ["installed", "1.8.4"]
    traffic = []

    @contextlib.contextmanager
    def guard(*args):
        if outcome == "backup":
            raise bridge.BackupInProgress()
        yield

    monkeypatch.setattr(bridge, "_backup_activation_guard", guard)

    def simulate(exe, *argv, cwd=None, timeout=120, extra_env=None):
        traffic.append((exe, argv))
        if exe.endswith("/dpkg-query"):
            return " ".join(state)
        if exe.endswith("/dpkg"):
            return "amd64" if "--print-architecture" in argv else ""
        if exe.endswith("/apt-cache"):
            version = argv[-1].split("=")[1]
            return f"Package: {apt.PACKAGE}\nVersion: {version}\nArchitecture: amd64\n" + (
                f"Filename: pool/mcd/noble/{apt.PACKAGE}_{version}_amd64.deb\n"
                f"SHA256: {hashlib.sha256(version.encode()).hexdigest()}\nSize: {len(version)}\n"
            )
        if exe.endswith("/dpkg-deb"):
            version = Path(argv[1]).read_text()
            return f"Package: {apt.PACKAGE}\nVersion: {version}\nArchitecture: amd64\n"
        assert exe.endswith("/apt-get")
        if "update" in argv:
            assert f"Dir::Etc::sourcelist={apt.SOURCE}" in argv and "Dir::Etc::sourceparts=-" in argv
            assert "Acquire::AllowInsecureRepositories=false" in argv
            return ""
        if "download" in argv:
            version = argv[-1].split("=")[1]
            (cwd / f"{apt.PACKAGE}_{version}_amd64.deb").write_text(version)
            return ""
        assert "Dir::Etc::sourcelist=/dev/null" in argv and "--no-remove" in argv
        path = Path(argv[-1])
        version = path.read_text()
        if "-s" in argv:
            if outcome == "foreign":
                return f"Inst {apt.PACKAGE} (1.8.5)\nConf python3 (3.12)"
            return f"Inst {apt.PACKAGE} ({version})\nConf {apt.PACKAGE} ({version})"
        assert "-y" in argv
        assert apt._journal(install_dir).is_file()
        if version == "1.8.5" and outcome in {"rolled_back", "interrupted"}:
            state[:] = ["half-configured", version]
            if outcome == "interrupted":
                raise KeyboardInterrupt
            raise apt.AptUpdateError("fixture postinst failed")
        if version == "1.8.4":
            assert "--allow-downgrades" in argv
        manifest.write_text(json.dumps({"version": version}))
        state[:] = ["installed", version]
        return ""

    def unattended(stage, pin, architecture, suite):
        assert apt._journal(install_dir).is_file()
        assert architecture == "amd64" and suite == "noble" and pin["version"] == "1.8.5"
        if outcome == "foreign":
            raise apt.AptUpdateError("runtime_apt_would_change_other_packages")
        if outcome in {"rolled_back", "interrupted"}:
            state[:] = ["half-configured", pin["version"]]
            if outcome == "interrupted":
                raise KeyboardInterrupt
            raise apt.AptUpdateError("fixture postinst failed")
        state[:] = ["installed", pin["version"]]
        manifest.write_text(json.dumps({"version": pin["version"]}))

    monkeypatch.setattr(apt, "_unattended_install", unattended)
    monkeypatch.setattr(apt, "_run", simulate)
    if outcome == "backup":
        with pytest.raises(bridge.BackupInProgress):
            apt.apply(install_dir, bridge, config, "1.8.4", "1.8.5", lambda: True)
        assert not cache.exists()
    elif outcome in {"foreign", "withdrawn"}:
        error = "runtime_apt_would_change_other_packages" if outcome == "foreign" else "runtime_apt_admission_changed"
        with pytest.raises(apt.AptUpdateError, match=error):
            apt.apply(install_dir, bridge, config, "1.8.4", "1.8.5", lambda: outcome != "withdrawn")
        assert not any("-y" in args for _, args in traffic)
    else:
        if outcome == "interrupted":
            with pytest.raises(KeyboardInterrupt):
                apt.apply(install_dir, bridge, config, "1.8.4", "1.8.5", lambda: True)
            assert apt._journal(install_dir).is_file()
            result = apt.recover(install_dir, bridge, config)
        else:
            result = apt.apply(install_dir, bridge, config, "1.8.4", "1.8.5", lambda: True)
        assert result["status"] == ("updated" if outcome == "updated" else "rolled_back")
    assert state == ["installed", "1.8.5" if outcome == "updated" else "1.8.4"]
    assert not apt._journal(install_dir).exists()
    assert not cache.exists() or not list(cache.iterdir())


def test_unattended_dpkg_hook_checks_plan_and_archive(monkeypatch, tmp_path):
    apt = _tool("mcd_runtime_apt.py")
    pin = {"version": "1.8.8", "filename": "mcd-initial-host_1.8.8_amd64.deb", "sha256": "a" * 64}
    monkeypatch.setattr(apt, "_run", lambda *args: "")
    filename = tmp_path / pin["filename"]
    files = []
    monkeypatch.setattr(apt, "_verify", lambda path, pin, arch: files.append((path, pin, arch)) or filename)
    prefix = "VERSION 2\nX=ignored\n\n"
    apt._check_dpkg_plan(iter((prefix
        + f"mcd-initial-host 1.8.7 < 1.8.8 {filename}\n"
        + "mcd-initial-host 1.8.7 < 1.8.8 **CONFIGURE**\n").splitlines(True)), pin, "amd64")
    assert files == [(tmp_path, pin, "amd64")]
    for action in (
        f"mcd-initial-host 1.8.7 < 1.8.9 {filename}\n",
        "mcd-initial-host 1.8.7 > - **REMOVE**\n",
        "another-package 3.2 < 3.3 **CONFIGURE**\n",
    ):
        with pytest.raises(apt.AptUpdateError, match="runtime_apt_plan_candidate_mismatch"):
            apt._check_dpkg_plan(iter((prefix + action).splitlines(True)), pin, "amd64")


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
