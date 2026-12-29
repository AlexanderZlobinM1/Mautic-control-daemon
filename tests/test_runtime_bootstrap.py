from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

import pytest


def _load_bridge():
    path = Path(__file__).parents[1] / "tools" / "mcd_runtime_bootstrap.py"
    spec = importlib.util.spec_from_file_location("mcd_runtime_bootstrap_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_split_runtime_requires_pinned_non_overlapping_wheels(tmp_path: Path) -> None:
    bridge = _load_bridge()
    component_dir = tmp_path / "components"
    component_dir.mkdir()
    carrier = tmp_path / "carrier.whl"
    with ZipFile(carrier, "w") as wheel:
        wheel.writestr("mcd_agent/__init__.py", "")
    manifest = {"wheel": carrier.name, "component_wheels": {}, "payload_sha256": {}}
    for distribution, module in bridge.COMPONENT_MODULES.items():
        version = "1.8.0a1"
        relative = f"components/{module}-{version}-py3-none-any.whl"
        path = tmp_path / relative
        with ZipFile(path, "w") as wheel:
            wheel.writestr(f"{module}/__init__.py", "")
            wheel.writestr(f"{module}-{version}.dist-info/RECORD", "")
        manifest["component_wheels"][distribution] = {"version": version, "wheel": relative}
        manifest["payload_sha256"][relative] = bridge._sha256(path)

    installed = bridge._runtime_component_wheels(tmp_path, manifest)
    assert {distribution for distribution, _module, _version, _path in installed} == {
        "mcd-scheduler-core", "mcd-mautic-queue-provider", "mcd-backup-provider",
    }
    backup = manifest["component_wheels"].pop("mcd-backup-provider")
    with pytest.raises(bridge.BridgeError, match="component wheel set is incomplete"):
        bridge._runtime_component_wheels(tmp_path, manifest)
    manifest["component_wheels"]["mcd-backup-provider"] = backup
    with ZipFile(carrier, "a") as wheel:
        wheel.writestr("mcd_scheduler_core/__init__.py", "")
    with pytest.raises(bridge.BridgeError, match="duplicates component modules"):
        bridge._runtime_component_wheels(tmp_path, manifest)
    path.write_bytes(b"corrupt wheel")
    with pytest.raises(bridge.BridgeError, match="component wheel checksum mismatch"):
        bridge._runtime_component_wheels(tmp_path, manifest)


def test_initial_install_refuses_existing_root_and_bad_archive_pin(tmp_path: Path) -> None:
    bridge = _load_bridge()
    config = tmp_path / "initial.toml"
    config.write_text('[profile]\nname = "custom"\n', encoding="utf-8")
    archive = tmp_path / "runtime.tar.gz"
    archive.write_bytes(b"incorrect archive bytes")
    install = tmp_path / "mcd"
    args = SimpleNamespace(install_dir=str(install), initialize_from_config=config, archive=str(archive),
                           expected_target="1.8.0", expected_archive_sha256="1" * 64,
                           expected_manifest_sha256="2" * 64)
    with pytest.raises(bridge.BridgeError, match="archive checksum mismatch"):
        bridge.initialize_runtime(args)
    assert not install.exists()
    install.mkdir()
    saved = install / "existing-config"
    saved.write_text("keep", encoding="utf-8")
    with pytest.raises(bridge.BridgeError, match="new managed runtime directory"):
        bridge.initialize_runtime(args)
    assert saved.read_text(encoding="utf-8") == "keep"


def test_offline_activation_recovery_restores_state_after_worker_exit(tmp_path: Path, monkeypatch) -> None:
    bridge = _load_bridge()
    install = tmp_path / "install"
    updates = install / "var" / "updates"
    updates.mkdir(parents=True)
    config = install / "etc" / "mcd.toml"
    config.parent.mkdir()
    config.write_text("old-config")
    (install / "var" / bridge.STATE_NAME).write_text("old-updater-state")
    unrelated = install / "var" / "taskstore.sqlite"
    unrelated.write_bytes(b"task state")
    previous_receipt = install / "var" / bridge.RECEIPT_NAME
    previous_receipt.write_text("old-receipt")
    runtime = install / "runtime"
    runtime.mkdir()
    (runtime / "old-runtime").touch()
    staged = updates / "runtime.next-bridge-fixture"
    staged.mkdir()
    (staged / "new-runtime").touch()
    previous = updates / "runtime.prev-bridge-fixture"
    site_dir = install / "venv" / "lib" / "site-packages"
    site_dir.mkdir(parents=True)
    wrapper = install / "venv" / "bin" / "mcd-cli"
    wrapper.parent.mkdir()
    wrapper.write_text("old-wrapper")
    (site_dir / "mcd_agent").mkdir()
    (site_dir / "mcd_agent" / "__init__.py").write_text("old-wheel")
    monkeypatch.setattr(bridge, "_venv_python", lambda _: site_dir / "unavailable-python")
    monkeypatch.setattr(bridge, "_site_dir", lambda _: site_dir)
    snapshot = bridge._snapshot_installed_runtime_package(install)
    pause = bridge._pause_path(install)
    pause.write_bytes(bridge.DURABLE_PAUSE_MARKER)
    bridge._prepare_activation_journal(
        install, config=config, systemd_path=None, package_snapshot=snapshot,
        stage=staged, previous_runtime=previous, target="candidate", barrier_created=True,
    )
    os.replace(runtime, previous)
    os.replace(staged, runtime)
    (site_dir / "mcd_agent" / "__init__.py").write_text("new-wheel")
    wrapper.write_text("new-wrapper")
    config.unlink()
    previous_receipt.write_text("interrupted-receipt")
    executable = Path(bridge.__file__)
    command = [sys.executable, "-I", str(executable), "--install-dir", str(install),
               "--sandbox", "--no-systemd", "--recover-pending"]
    result = subprocess.run(command, capture_output=True, text=True, check=True)
    assert json.loads(result.stdout) == {"status": "rolled_back", "target": "candidate"}
    assert (runtime / "old-runtime").exists()
    assert (site_dir / "mcd_agent" / "__init__.py").read_text() == "old-wheel"
    assert wrapper.read_text() == "old-wrapper"
    assert config.read_text() == "old-config"
    assert unrelated.read_bytes() == b"task state"
    assert previous_receipt.read_text() == "old-receipt"
    assert not pause.exists()
    assert json.loads(subprocess.run(command, capture_output=True, text=True, check=True).stdout) == {"status": "idle"}
    pause.write_bytes(bridge.DURABLE_PAUSE_MARKER)
    assert json.loads(subprocess.run(command, capture_output=True, text=True, check=True).stdout) == {
        "status": "discarded_unstarted_activation",
    }
    pause.write_text("operator pause\n")
    assert json.loads(subprocess.run(command, capture_output=True, text=True, check=True).stdout) == {"status": "idle"}
    assert pause.read_text() == "operator pause\n"


def test_backup_leases_protect_activation_in_both_directions(tmp_path: Path) -> None:
    import fcntl

    bridge = _load_bridge()
    locks = tmp_path / "locks"
    locks.mkdir()
    config = tmp_path / "mcd.toml"
    config.write_text('[backup]\nhost_name=" fixture "\nlock_dir="locks"\n')
    backup_lock = locks / "backup-fixture.lock"
    with backup_lock.open("a+") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(bridge.BackupInProgress), bridge._backup_activation_guard(tmp_path, config):
            pytest.fail("activation entered with a live backup")
    with bridge._backup_activation_guard(tmp_path, config), backup_lock.open("a+") as contender:
        with pytest.raises(BlockingIOError):
            fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
    with backup_lock.open("a+") as contender:
        fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_apt_bridge_checks_inherited_backup_lease_during_preflight_and_activation(tmp_path, monkeypatch):
    import fcntl

    bridge = _load_bridge()
    install = tmp_path / "install"
    config = install / "etc" / "mcd.toml"
    config.parent.mkdir(parents=True)
    config.write_text('[backup]\nhost_name="fixture"\nlock_dir="locks"\n')
    archive = tmp_path / "candidate.tar.gz"
    archive.touch()
    lease = install / "locks" / "backup-fixture.lock"
    lease.parent.mkdir()
    owner = os.getpid()
    observed = []

    def verify_lease(path, owner_pid):
        observed.append((path, owner_pid))
        with path.open("a+") as contender, pytest.raises(BlockingIOError):
            fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return path == lease and owner_pid == owner

    def extract(_archive, stage):
        stage.mkdir()
        return {"version": "1.8.8"}

    def stop_before_mutation(*_args, **_kwargs):
        raise bridge.BridgeError("reached scheduler barrier with inherited lease")

    monkeypatch.setattr(bridge, "_backup_lease_held_by", verify_lease)
    monkeypatch.setattr(bridge, "_extract_archive", extract)
    monkeypatch.setattr(bridge, "_installed_distribution_version", lambda _install: "1.8.7")
    monkeypatch.setattr(bridge, "_capture_profile_authority", lambda *_args: {})
    monkeypatch.setattr(bridge, "_scheduler_status", lambda *_args: {})
    monkeypatch.setattr(bridge, "_require_runtime_profile_closure", lambda *_args: {})
    monkeypatch.setattr(bridge, "_scheduler_barrier", stop_before_mutation)

    args = bridge._parser().parse_args([
        "--install-dir", str(install), "--archive", str(archive), "--backup-lease-owner", str(owner),
    ])
    with lease.open("a+") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(bridge.BridgeError, match="reached scheduler barrier with inherited lease"):
            bridge.bridge(args)
    assert observed == [(lease, owner), (lease, owner)]


def test_scheduler_status_uses_package_entrypoint_and_parses_json(tmp_path: Path) -> None:
    bridge = _load_bridge()
    config = tmp_path / "mcd.toml"
    config.write_text("[runtime]\n", encoding="utf-8")
    expected = {"paused": False, "running_tasks": 1, "tracked_running_tasks": 1}
    completed = SimpleNamespace(returncode=0, stdout='{"paused": false, "running_tasks": 1, "tracked_running_tasks": 1}\n', stderr="")

    with patch.object(bridge, "_venv_python", return_value=tmp_path / "venv" / "bin" / "python"), patch.object(
        bridge, "_run", return_value=completed
    ) as run:
        observed = bridge._scheduler_status(tmp_path, config)

    assert observed == expected
    run.assert_called_once_with(
        [
            str(tmp_path / "venv" / "bin" / "python"),
            "-m",
            "mcd_agent",
            "scheduler",
            "--config",
            str(config),
            "status",
            "--verbose",
            "--json",
        ],
        cwd=tmp_path,
        check=False,
    )


def test_scheduler_status_does_not_call_missing_cli_module_dispatch(tmp_path: Path) -> None:
    bridge = _load_bridge()
    config = tmp_path / "mcd.toml"
    config.write_text("[runtime]\n", encoding="utf-8")
    completed = SimpleNamespace(returncode=0, stdout="", stderr="")

    with patch.object(bridge, "_venv_python", return_value=tmp_path / "python"), patch.object(
        bridge, "_run", return_value=completed
    ) as run:
        observed = bridge._scheduler_status(tmp_path, config)

    assert observed == {"status": "invalid_json"}
    assert run.call_args.args[0][1:3] == ["-m", "mcd_agent"]


def test_bridge_removes_only_stale_mcd_distribution_metadata(tmp_path: Path) -> None:
    bridge = _load_bridge()
    stale = [
        tmp_path / "mcd_agent-1.5.172.dist-info",
        tmp_path / "mcd_agent-1.5.177.dist-info",
        tmp_path / "mcd_agent-1.5.179.dist-info",
        tmp_path / "mcd_agent-1.5.181.dist-info",
    ]
    unrelated = tmp_path / "unrelated-7.2.dist-info"
    for path in [*stale, unrelated]:
        path.mkdir()

    removed = bridge._remove_agent_distribution_metadata(tmp_path)

    assert removed == [path.name for path in stale]
    assert all(not path.exists() for path in stale)
    assert unrelated.is_dir()


def test_bridge_preserves_scenario_cache_across_runtime_swap(tmp_path: Path) -> None:
    bridge = _load_bridge()
    active = tmp_path / "runtime"
    staged = tmp_path / "runtime.next"
    scenario = active / "scenario" / "mautic-upgrade" / "1.0.0" / "scenario.sh"
    scenario.parent.mkdir(parents=True)
    scenario.write_text("#!/bin/sh\n", encoding="utf-8")
    staged.mkdir()

    assert bridge._preserve_runtime_cache(active, staged) == ["scenario"]
    assert (staged / "scenario" / "mautic-upgrade" / "1.0.0" / "scenario.sh").read_bytes() == b"#!/bin/sh\n"

    (staged / "scenario").rename(tmp_path / "copied-scenario")
    (scenario.parent / "escape").symlink_to(tmp_path)
    try:
        bridge._preserve_runtime_cache(active, staged)
    except bridge.BridgeError as exc:
        assert str(exc) == "runtime mutable cache contains a symlink: scenario"
    else:
        raise AssertionError("mutable scenario cache symlinks must fail closed")


def test_bridge_successful_replay_is_read_only_and_hash_bound(tmp_path: Path) -> None:
    bridge = _load_bridge()
    install = tmp_path / "install"
    source = install / "runtime"
    source.mkdir(parents=True)
    (source / "mcd-runtime-manifest.json").write_text('{"version":"1.5.182"}\n', encoding="utf-8")
    receipt_path = install / "var" / "runtime-bootstrap-receipt.json"
    receipt_path.parent.mkdir(parents=True)
    receipt = {
        "schema": bridge.RECEIPT_SCHEMA,
        "status": "success",
        "target": "1.5.182",
        "archive_sha256": "a" * 64,
    }
    receipt_path.write_text(json.dumps(receipt) + "\n", encoding="utf-8")
    with patch.object(bridge, "_install_runtime_probe", return_value={"metadata_version": "1.5.182"}) as probe:
        observed = bridge._successful_replay(install, "a" * 64, "1.5.182")

    assert observed is not None
    assert observed["idempotent_replay"] is True
    assert observed["readback"] == {"metadata_version": "1.5.182"}
    probe.assert_called_once_with(install, "1.5.182")
    assert receipt_path.read_text(encoding="utf-8") == json.dumps(receipt) + "\n"


def test_same_version_runtime_rebuild_requires_explicit_exact_pins(tmp_path: Path) -> None:
    bridge = _load_bridge()
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    current = runtime / bridge.MANIFEST_NAME
    staged = tmp_path / "staged-manifest.json"
    current.write_text('{"version":"1.7.1","payload_sha256":{"wheel":"a"}}\n', encoding="utf-8")
    staged.write_text('{"version":"1.7.1","payload_sha256":{"wheel":"b"}}\n', encoding="utf-8")
    args = SimpleNamespace(
        allow_same_version_rebuild=True,
        expected_target="1.7.1",
        expected_archive_sha256="a" * 64,
        expected_manifest_sha256=bridge._sha256(staged),
    )

    assert bridge._same_version_pinned_rebuild_allowed(
        args,
        original_dir=runtime,
        runtime_dir=runtime,
        current_manifest=current,
        staged_manifest=staged,
        current_version="1.7.1",
        target_version="1.7.1",
    ) is True

    args.expected_archive_sha256 = ""
    try:
        bridge._same_version_pinned_rebuild_allowed(
            args,
            original_dir=runtime,
            runtime_dir=runtime,
            current_manifest=current,
            staged_manifest=staged,
            current_version="1.7.1",
            target_version="1.7.1",
        )
    except bridge.BridgeError as exc:
        assert str(exc) == "same-version rebuild requires exact target and archive pins"
    else:
        raise AssertionError("missing archive pin must fail closed")


def test_same_version_runtime_rebuild_rejects_identical_active_manifest(tmp_path: Path) -> None:
    bridge = _load_bridge()
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    current = runtime / bridge.MANIFEST_NAME
    staged = tmp_path / "staged-manifest.json"
    payload = '{"version":"1.7.1","payload_sha256":{"wheel":"a"}}\n'
    current.write_text(payload, encoding="utf-8")
    staged.write_text(payload, encoding="utf-8")
    args = SimpleNamespace(
        allow_same_version_rebuild=True,
        expected_target="1.7.1",
        expected_archive_sha256="a" * 64,
        expected_manifest_sha256=bridge._sha256(staged),
    )

    try:
        bridge._same_version_pinned_rebuild_allowed(
            args,
            original_dir=runtime,
            runtime_dir=runtime,
            current_manifest=current,
            staged_manifest=staged,
            current_version="1.7.1",
            target_version="1.7.1",
        )
    except bridge.BridgeError as exc:
        assert str(exc) == "same-version rebuild is already active but has no matching success receipt"
    else:
        raise AssertionError("identical active manifest must not be reinstalled")
