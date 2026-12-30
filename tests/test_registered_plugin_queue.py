from contextlib import closing
from collections import deque
from dataclasses import dataclass
import hashlib
import io
import json
import tarfile
import zipfile
import sys
from pathlib import Path
from types import SimpleNamespace
from urllib.error import URLError

import pytest

from mcd_agent import api_plugin_queue, daemon, plugin_jobs
from mcd_agent.api import APIError, MCDAPIService
from mcd_agent.enrollment import EnrollmentResult
from mcd_agent.models import MauticInstall
from mcd_scheduler_core.store import SQLiteTaskStore
from test_external_component_cache import OPERATIONS as FILESYSTEM_OPERATIONS
from test_external_component_cache import _archive, _binding, _catalog, _row
from test_mcd_api import _config


def _publication(data=b"published bytes"):
    row = {
        "plugin_uid": "fixture:7.2", "package_uid": "fixture-stable:7.2",
        "package": "fixture-2.0.0.zip", "version": "2.0.0", "bundle": "FixtureBundle",
        "size_bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(), "enabled": True,
    }
    manifest = {"manifest_version": 1, "mautic_major": 7, "plugins": [row]}
    digest = hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    inputs = {
        "plugin_uid": row["plugin_uid"], "package_uid": row["package_uid"], "manifest_sha256": digest,
        "plugin_package": row["package"], "target_version": row["version"],
    }
    return manifest, inputs, [{"id": row["package_uid"], "sha256": row["sha256"], "size": len(data)}]


def test_registered_catalog_verifies_manifest_and_archive_on_one_origin(monkeypatch, tmp_path):
    registration = {
        "host_uid": "host", "agent_id": "agent", "generation": 8, "catalog_credential": "fixture-catalog",
        "mcc_origin": "https://mcc.example",
    }
    data = b"published bytes"
    manifest, inputs, pins = _publication(data)
    calls = []

    def open_request(req, *, timeout):
        assert req.get_header("Authorization") == "Bearer fixture-catalog"
        assert req.full_url.startswith("https://mcc.example/api/v1/agent/catalog/plugins")
        calls.append(req)
        if req.get_method() == "POST":
            assert json.loads(req.data) == {
                "schema": "mcd-plugin-catalog-request-v1", "host_uid": "host", "agent_id": "agent",
                "generation": 8, "mautic_major": 7, "manifest_sha256": inputs["manifest_sha256"],
            }
            return io.BytesIO(json.dumps(manifest).encode())
        assert req.full_url.endswith(f'/artifacts/{pins[0]["sha256"]}/fixture-stable%3A7.2')
        return io.BytesIO(data)

    monkeypatch.setattr(api_plugin_queue, "request", SimpleNamespace(
        build_opener=lambda policy: SimpleNamespace(open=open_request),
    ))
    install = SimpleNamespace(mautic_major=7)
    digest, selections = api_plugin_queue._validate("plugin-install", inputs, pins)
    publication = api_plugin_queue._read_publication(registration, None, install, digest, selections, tmp_path)
    archive, _ = publication.packages[inputs["package_uid"]]
    assert archive.read_bytes() == data
    assert [req.get_method() for req in calls] == ["POST", "GET"]

    calls.clear()
    assert api_plugin_queue._read_publication(registration, None, install, digest, selections, tmp_path) == publication
    assert calls == []
    archive.write_bytes(b"corrupt")
    assert api_plugin_queue._read_publication(registration, None, install, digest, selections, tmp_path) == publication
    assert archive.read_bytes() == data
    assert [req.get_method() for req in calls] == ["GET"]

    calls.clear()
    (tmp_path / f"{digest}.json").unlink()
    manifest["plugins"][0]["version"] = "2.0.1"
    with pytest.raises(ValueError, match="plugin_catalog_manifest_mismatch"):
        api_plugin_queue._read_publication(registration, None, install, digest, selections, tmp_path)
    assert [req.get_method() for req in calls] == ["POST"]


def _batch_publication():
    manifest, first, first_pin = _publication()
    other, second, second_pin = _publication(b"another archive")
    second_row = other["plugins"][0]
    second_row.update(plugin_uid="other:7.2", package_uid="other-stable:7.2", package="other-2.0.0.zip")
    second.update(plugin_uid=second_row["plugin_uid"], package_uid=second_row["package_uid"],
                  plugin_package=second_row["package"])
    second_pin[0]["id"] = second["package_uid"]
    manifest["plugins"].append(second_row)
    digest = hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    selections = [{key: value for key, value in item.items() if key != "manifest_sha256"}
                  for item in (first, second)]
    return manifest, {"manifest_sha256": digest, "selections": selections}, [*second_pin, *first_pin]


def test_list_validates_distinct_packages_and_matches_pins_by_uid():
    _, inputs, pins = _batch_publication()
    _, selected = api_plugin_queue._validate("plugin-update", inputs, pins)
    assert [pin["id"] for _, pin in selected] == [row["package_uid"] for row in inputs["selections"]]
    for bad in ([], [inputs["selections"][0]] * 2):
        with pytest.raises(ValueError):
            api_plugin_queue._validate("plugin-update", {**inputs, "selections": bad}, pins)
    with pytest.raises(ValueError, match="plugin_artifact_pin_invalid"):
        api_plugin_queue._validate("plugin-update", inputs, [pins[0], pins[0]])

    removals = [{key: row[key] for key in ("plugin_uid", "package_uid")} for row in inputs["selections"]]
    removal_request = {**inputs, "selections": removals}
    assert api_plugin_queue._validate("plugin-remove", removal_request, [])[1] == [(row, None) for row in removals]
    with pytest.raises(ValueError, match="plugin_request_invalid"):
        api_plugin_queue._validate("plugin-remove", removal_request, pins)


def test_registered_list_worker_prepares_every_archive_before_one_native_call(monkeypatch, tmp_path, capsys):
    from mcd_agent import plugins

    @dataclass
    class Config:
        state_db_path: str
        custom_cache_dir: str
        mcc_url: str | None = None
        mcc_token: str | None = None
        plugins_repo_fallback_ip: str | None = None

    config = Config(str(tmp_path / "state.db"), str(tmp_path / "cache"))
    config.mcc_url = "https://legacy.example"
    config.mcc_token = "must-not-be-sent"
    root = tmp_path / "mautic"
    root.mkdir()
    install = MauticInstall(
        name="fixture", root=str(root), console_path=str(root / "bin/console"),
        instance_uid="instance-0042", mautic_major=7, source="fixture",
    )
    registration = {
        "host_uid": "host", "agent_id": "agent", "registration_id": "registered", "generation": 8,
        "catalog_credential": "fixture-catalog", "mcc_origin": "https://mcc.example",
        "capabilities": ["plugin-update"],
    }
    manifest, inputs, pins = _batch_publication()
    data = {"fixture-stable%3A7.2": b"published bytes", "other-stable%3A7.2": b"another archive"}
    downloads = []
    component_paths = []
    component_data = _archive("1.0.3")
    component_row = _row("1.0.3", component_data)
    component_catalog = _catalog(component_row)
    component_manifest = {
        "manifest_version": 1,
        "items": [{"type": "script", **component_row}],
        "operation_bindings": [
            _binding(operation, component_row, include_size=True) for operation in FILESYSTEM_OPERATIONS
        ],
    }
    component_base = "https://mcc.example/api/v1/agent/custom-components/plugin-filesystem-component/"
    component_available = False
    component_archive = component_data + b"unexpected"

    def open_request(req, *, timeout):
        assert req.get_header("Authorization") == "Bearer fixture-catalog"
        assert req.full_url.startswith("https://mcc.example/")
        if req.full_url.startswith(component_base):
            resource = req.full_url.removeprefix(component_base)
            component_paths.append(resource)
            if not component_available:
                raise URLError("offline")
            if resource == "catalog":
                return io.BytesIO(json.dumps(component_catalog).encode())
            if resource == "manifest":
                return io.BytesIO(json.dumps(component_manifest).encode())
            assert resource == f"artifacts/{component_row['sha256']}"
            return io.BytesIO(component_archive)
        downloads.append(req.get_method())
        if req.get_method() == "POST":
            assert json.loads(req.data)["manifest_sha256"] == inputs["manifest_sha256"]
            return io.BytesIO(json.dumps(manifest).encode())
        return io.BytesIO(data[req.full_url.rsplit("/", 1)[1]])

    calls = []
    monkeypatch.setattr(api_plugin_queue, "load_config", lambda *args, **kwargs: config)
    monkeypatch.setattr(api_plugin_queue, "load_cached_install", lambda *args, **kwargs: install)
    monkeypatch.setattr(api_plugin_queue, "instance_maintenance_paused", lambda *args: False)
    monkeypatch.setattr("mcd_agent.api.registration_for_state", lambda *args, **kwargs: registration)
    monkeypatch.setattr(api_plugin_queue.request, "build_opener",
                        lambda policy: SimpleNamespace(open=open_request))
    monkeypatch.setattr(api_plugin_queue.request, "urlopen", lambda *_a, **_kw: pytest.fail("Legacy provider refresh"))

    monkeypatch.setattr(plugins, "_select_install_with_db", lambda *_: install)
    monkeypatch.setattr(plugins, "_plugin_config_for_install_root", lambda cfg, _: cfg)
    monkeypatch.setattr(plugins, "_resolve_plugins_dir", lambda *a, **kw: root / "plugins")
    monkeypatch.setattr(plugins, "_plugin_interaction_context", lambda *a, **kw: None)
    monkeypatch.setattr(plugins, "_registered_plugin_bundles", lambda *_: [])
    monkeypatch.setattr(plugins, "_validate_selected_exclusive_conflicts", lambda *a, **kw: None)
    monkeypatch.setattr(plugins, "_auto_remove_conflicting_installed_bundles", lambda *a, **kw: [])
    rows = [
        {**row, "idx": index, "item": row, "selectable": True, "status": status,
         "installed_version": installed_version, "server_version": row["version"]}
        for index, (row, status, installed_version) in enumerate(
            zip(manifest["plugins"], ("MISSING", "UPDATE"), ("-", "1.0.0"), strict=True), 1,
        )
    ]

    def native_catalog(*, config, install, publication):
        assert publication.manifest == manifest
        return publication.manifest_url, None, install.root, rows

    def native_files(**kwargs):
        calls.append(kwargs)
        assert {row["package_uid"]: row["_prepared_archive"].read_bytes() for row in kwargs["selected"]} == {
            "fixture-stable:7.2": b"published bytes", "other-stable:7.2": b"another archive",
        }
        print("MCD_PLUGIN_APPLY_RESULT=" + json.dumps({
            "schema": "mcd-plugin-apply-result-v1", "operation": "plugin_apply", "event": "completed",
            "terminal": True, "overall_status": "success", "rc": 0, "files_applied": True,
            "post_step_status": "success", "cache_inventory_confirmed": True,
        }))
        return True

    monkeypatch.setattr(plugins, "_build_plugin_rows", native_catalog)
    monkeypatch.setattr(plugins, "_apply_plugin_file_changes", native_files)
    payload = json.dumps({"operation": "plugin-update", "input": inputs, "pins": pins})
    command = [
        "--config", "fixture.toml", "--root", str(root), "--instance-uid", install.instance_uid,
        "--operation-id", "fixture-batch", "--generation", "8",
        "--request", payload[:100], "--request", payload[100:],
    ]
    assert api_plugin_queue.main(command) == 2
    assert "MCD_REGISTERED_PLUGIN_ERROR=preflight:external_component_catalog_unavailable" in capsys.readouterr().out
    assert component_paths == ["catalog"]
    assert not calls and not downloads

    component_paths.clear()
    component_available = True
    assert api_plugin_queue.main(command) == 2
    assert "MCD_REGISTERED_PLUGIN_ERROR=preflight:external_component_activation_failed" in capsys.readouterr().out
    expected_component_paths = ["catalog", "manifest", f"artifacts/{component_row['sha256']}"]
    assert component_paths == expected_component_paths
    assert not calls and not downloads

    component_paths.clear()
    component_archive = component_data
    data["other-stable%3A7.2"] = b"another archivE"
    assert api_plugin_queue.main(command) == 2
    assert "plugin_artifact_digest_mismatch" in capsys.readouterr().out
    assert calls == []
    assert downloads == ["POST", "GET", "GET"]
    assert component_paths == expected_component_paths
    data["other-stable%3A7.2"] = b"another archive"
    downloads.clear()
    component_paths.clear()
    assert api_plugin_queue.main(command) == 0
    assert downloads == ["GET"]
    assert component_paths == []
    call, = calls
    assert call["install"].instance_uid == install.instance_uid
    assert call["operation_id"] == "fixture-batch"
    assert call["action"] == "update"
    assert {row["status"] for row in call["selected"]} == {"MISSING", "UPDATE"}
    terminal = plugin_jobs.terminal_from_output(capsys.readouterr().out)
    assert terminal["operation_id"] == "fixture-batch"
    assert terminal["instance_uid"] == install.instance_uid
    assert terminal["package_uids"] == ["fixture-stable:7.2", "other-stable:7.2"]


@pytest.mark.parametrize("filename", ["plugin.zip", "plugin.tar.gz"])
def test_prepared_archive_preserves_decoder_and_reuses_previous_digest_cache(tmp_path, filename):
    encoded = io.BytesIO()
    member = "FixtureBundle/Config/config.php"
    content = b"<?php return [];"
    if filename.endswith(".zip"):
        with zipfile.ZipFile(encoded, "w") as archive:
            archive.writestr(member, content)
    else:
        with tarfile.open(fileobj=encoded, mode="w:gz") as archive:
            entry = tarfile.TarInfo(member)
            entry.size = len(content)
            archive.addfile(entry, io.BytesIO(content))
    data = encoded.getvalue()
    pin = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
    url = f"https://fixture.example/{filename}"
    token = "Bearer fixture"
    downloads = []

    def download(req, timeout):
        assert req.full_url == url and req.get_header("Authorization") == token
        downloads.append(req)
        return io.BytesIO(data)

    opener = SimpleNamespace(open=download)
    path = api_plugin_queue._prepare_archive(tmp_path, filename, pin, url, token, opener)
    assert path.read_bytes() == data
    assert path.name.startswith(pin["sha256"])
    if filename.endswith(".zip"):
        with zipfile.ZipFile(path) as archive:
            assert archive.read(member) == content
    else:
        with tarfile.open(path) as archive:
            assert archive.extractfile(member).read() == content
    assert len(downloads) == 1

    # In 1.8.5 the same verified tar bytes may already be under a .zip name.
    path.rename(tmp_path / f"{pin['sha256']}.zip")
    restored = api_plugin_queue._prepare_archive(tmp_path, filename, pin, url, token, opener)
    assert restored == path and restored.read_bytes() == data
    assert len(downloads) == 1


def test_prepared_archive_reaches_native_applier_without_redownloading(monkeypatch, tmp_path):
    from mcd_agent import plugins

    data = b"prepared-plugin"
    archive = tmp_path / "plugin.zip"
    archive.write_bytes(data)
    plugin_dir = tmp_path / "plugins"
    plugin_dir.mkdir()
    calls = []

    def apply(cfg, *, operation, runtime):
        assert operation == "plugin_filesystem_apply"
        assert Path(runtime["archive_path"]).read_bytes() == data
        calls.append(operation)
        return {"status": "applied"}

    monkeypatch.setattr(plugins, "_resolve_plugins_dir", lambda *a, **kw: plugin_dir)
    monkeypatch.setattr(plugins, "_configured_plugin_filesystem_operation", apply)
    monkeypatch.setattr(plugins, "_fetch_file", lambda *a, **kw: pytest.fail("unnecessary archive download"))
    cfg = SimpleNamespace()
    kwargs = {
        "config": cfg, "root": str(tmp_path), "bundle": "FixtureBundle",
        "package_url": "https://mcc.example/digest-pinned-package", "token": None, "fallback_ip": None,
        "state_filename": ".mcd-plugin.json", "state_payload": {"sha256": hashlib.sha256(data).hexdigest()},
        "prepared_archive": archive,
    }
    plugins._install_or_replace_plugin(**kwargs)
    assert calls == ["plugin_filesystem_apply"]
    archive.write_bytes(b"changed")
    with pytest.raises(RuntimeError, match="plugin_archive_digest_mismatch"):
        plugins._install_or_replace_plugin(**kwargs)
    assert calls == ["plugin_filesystem_apply"]


@pytest.mark.parametrize("wire", ["flat", "single-list", "multi-list"])
def test_registered_plugin_mutation_replays_same_queue_and_reads_native_receipt(monkeypatch, tmp_path, wire):
    cfg = _config(tmp_path)
    Path(cfg.config_file_path).touch()
    cfg.command_timeout_sec = 60
    cfg.state_backend = "mysql_hybrid"
    cfg.state_mysql_host = "127.0.0.1"
    cfg.state_mysql_user = "root"
    cfg.scheduler_pause_flag_path = str(tmp_path / "scheduler.pause")
    cfg.backup_enabled = True
    cfg.backup_schedule_enabled = False
    cfg.worker_watchdog_sec = 0
    root = tmp_path / "mautic"
    root.mkdir()
    install = MauticInstall(
        name="fixture", root=str(root), console_path=str(root / "bin/console"),
        instance_uid="instance-0042", source="fixture",
    )
    service = MCDAPIService(cfg)
    service.credentials.install_registration(
        EnrollmentResult(
            "registration", "fixture-host", "fixture-agent", 5,
            "https://fixture-agent.example/api/v1/agent", "enrolled",
            "https://mcc.example", "fixture-state", "fixture-catalog",
        ), "fixture-inbound",
    )
    headers = {"Authorization": "Bearer fixture-inbound"}
    other_root = tmp_path / "neighbor"
    other_root.mkdir()
    neighbor = MauticInstall(
        name="neighbor", root=str(other_root), console_path=str(other_root / "bin/console"),
        instance_uid="instance-0043", source="fixture",
    )
    for target in (install, neighbor):
        console = Path(target.console_path)
        console.parent.mkdir()
        console.touch()
    installs = {target.instance_uid: target for target in (install, neighbor)}
    monkeypatch.setattr(api_plugin_queue, "load_cached_install", lambda cfg, *, instance_uid, root=None: installs[instance_uid])
    monkeypatch.setattr(api_plugin_queue, "instance_maintenance_paused", lambda *a: False)
    def no_provider_preflight(*_args, **_kwargs):
        pytest.fail("API admission and capabilities must not prepare the filesystem component")

    monkeypatch.setattr("mcd_agent.plugins.plugin_filesystem_component_preflight", no_provider_preflight)
    _, capabilities = service.request("GET", "/api/v1/agent/capabilities", headers=headers)
    assert capabilities["api_capabilities"]["plugin_operations"] == [
        "plugin-install", "plugin-reinstall", "plugin-remove", "plugin-status", "plugin-update",
    ]
    _, inputs, pins = _batch_publication() if wire == "multi-list" else _publication()
    if wire == "single-list":
        digest = inputs.pop("manifest_sha256")
        inputs = {"manifest_sha256": digest, "selections": [inputs]}
    body = {
        "schema": "mcd-agent-operation-request-v1", "operation": "plugin-update" if wire == "multi-list" else "plugin-install",
        "operation_id": "plugin-op", "idempotency_key": "plugin-key",
        "scope": {"host_uid": "fixture-host", "instance_uid": install.instance_uid},
        "input": inputs, "artifact_pins": pins,
    }
    assert service.request("POST", "/api/v1/agent/operations", body=body, headers=headers)[0] == 202
    assert service.request("POST", "/api/v1/agent/operations", body=body, headers=headers)[1]["status"] == "queued"
    other_body = {
        **body, "operation_id": "plugin-neighbor", "idempotency_key": "neighbor-key",
        "scope": {**body["scope"], "instance_uid": neighbor.instance_uid},
    }
    for _ in range(2):
        status, receipt = service.request("POST", "/api/v1/agent/operations", body=other_body, headers=headers)
        assert status == 202 and receipt["status"] == "queued"

    def native_receipt(request_body):
        return plugin_jobs.with_receipt({
            "schema": "mcd-plugin-operation-result-v2", "operation_id": request_body["operation_id"],
            "instance_uid": request_body["scope"]["instance_uid"],
            "action": api_plugin_queue.MUTATIONS[request_body["operation"]], "terminal": True,
            "status": "success", "rc": 0,
        })

    native = native_receipt(body)
    neighbor_native = native_receipt(other_body)

    def lookup(_config, *, instance_uid, root):
        target = installs[instance_uid]
        assert target.root == root
        return target

    monkeypatch.setattr("mcd_agent.mautic_local_context.load_cached_install", lookup)
    # Keep launch, durable attempt, and completion real. The offline child
    # substitutes only for the native plugin executor's filesystem work.
    spawn = daemon._spawn_command
    launched = []

    def fixture_child(*, args, **kwargs):
        task_type = kwargs["ownership"]["type"]
        launched.append((task_type, kwargs["root"]))
        if task_type == "plugins_apply":
            assert "-m" in args and "mcd_agent.api_plugin_queue" in args
            assert args[args.index("--root") + 1] == kwargs["root"]
            operation_id = args[args.index("--operation-id") + 1]
            receipt = {"plugin-op": native, "plugin-neighbor": neighbor_native}[operation_id]
            child = "print(" + repr("MCD_PLUGIN_OPERATION_RESULT=" + json.dumps(receipt)) + ")"
        else:
            assert task_type == "cache_clear"
            child = "pass"
        return spawn(args=[sys.executable, "-c", child], **kwargs)

    monkeypatch.setattr(daemon, "_spawn_command", fixture_child)

    with closing(api_plugin_queue.HybridTaskStore(cfg.state_db_path, cfg)) as store:
        assert not store._mysql_mode
        row, = store.pending_manual_requests(str(root))
        assert row["task_type"] == "plugins_apply"
        assert row["request_instance_uid"] == install.instance_uid
        assert row["request_key"] == "mcd-api:5:plugin-op"
        assert "fixture-catalog" not in row["command_str"]
        from mcd_scheduler_core.model import COMMAND_SEPARATOR

        tokens = row["command_str"].split(COMMAND_SEPARATOR)
        queued = json.loads("".join(part.removeprefix("--request=") for part in tokens if part.startswith("--request=")))
        assert queued == {"operation": body["operation"], "input": inputs, "pins": pins}
        neighboring_row, = store.pending_manual_requests(str(other_root))
        assert neighboring_row["request_key"] == "mcd-api:5:plugin-neighbor"
        assert neighboring_row["request_instance_uid"] == neighbor.instance_uid
        assert row["id"] != neighboring_row["id"]

        running, popens = {}, {}
        rings = {name: deque() for name in (
            "seg_sql_ring", "seg_prio_ring", "seg_reg_ring", "trg_prio_ring",
            "trg_reg_ring", "reb_prio_ring", "reb_reg_ring",
        )}
        kwargs = dict(config=cfg, store=store, running=running, popens=popens)

        # The routine planner has no plugin work, including when its DB
        # context is unavailable. The durable job is picked up by its own tick.
        def unexpected_db_read():
            pytest.fail("plugin dispatch consulted the routine segment planner")

        daemon._dispatch_manual_requests_for_root(
            **kwargs, root=str(root), db=SimpleNamespace(fetch_published_segment_filters=unexpected_db_read),
            **rings,
        )
        assert launched == []

        Path(cfg.scheduler_pause_flag_path).touch()
        daemon._dispatch_plugin_manual_request(**kwargs, backup_running=False)
        Path(cfg.scheduler_pause_flag_path).unlink()
        daemon._dispatch_plugin_manual_request(**kwargs, backup_running=True)
        with daemon.instance_dispatch_fence(cfg, str(root), exclusive=True):
            daemon._dispatch_plugin_manual_request(**kwargs, backup_running=False)
        assert not launched
        assert store.get_manual_request_status(row["id"]) == "pending"
        assert store.get_manual_request_status(neighboring_row["id"]) == "pending"

        cache_request = store.enqueue_bound_request(
            root=str(root), task_type="cache_clear", entity_id=None, command_str="fixture",
            timeout_sec=60, subject_id=install.instance_uid, request_key="routine-first",
        )
        daemon._dispatch_manual_requests_for_root(**kwargs, root=str(root), **rings)
        daemon._dispatch_plugin_manual_request(**kwargs, backup_running=False)
        assert launched == [("cache_clear", str(root)), ("plugins_apply", str(root))]
        assert store.get_manual_request_status(row["id"]) == "launched"
        assert store.get_manual_request_status(cache_request) == "launched"
        assert {item["manual_request_id"] for item in store.running_rows()} == {row["id"], cache_request}

        daemon._dispatch_plugin_manual_request(**kwargs, backup_running=False)
        assert store.get_manual_request_status(neighboring_row["id"]) == "pending"

        # Finish only the routine, then verify a second routine can start
        # while the original plugin still owns the one host-wide plugin slot.
        popens[daemon._task_key(str(root), "cache_clear", None)].wait(timeout=10)
        daemon._monitor_running(**kwargs, task_type="cache_clear")
        second_routine = store.enqueue_bound_request(
            root=str(root), task_type="cache_clear", entity_id=None, command_str="fixture",
            timeout_sec=60, subject_id=install.instance_uid, request_key="routine-second",
        )
        daemon._dispatch_manual_requests_for_root(**kwargs, root=str(root), **rings)
        assert store.get_manual_request_status(second_routine) == "launched"

        for proc in list(popens.values()):
            proc.wait(timeout=10)
        daemon._monitor_running(**kwargs, task_type="plugins_apply")
        assert store.get_manual_request_status(row["id"]) == "done"
        assert store.get_manual_request_status(second_routine) == "launched"
        daemon._monitor_running(**kwargs)
        assert not running
        assert store.get_manual_request_status(neighboring_row["id"]) == "pending"
    _, receipt = service.request("GET", "/api/v1/agent/receipts/plugin-op", headers=headers)
    assert receipt["status"] == "succeeded"
    assert receipt["result"]["plugin_receipt"] == native
    _, other_receipt = service.request("GET", "/api/v1/agent/receipts/plugin-neighbor", headers=headers)
    assert other_receipt["status"] == "queued"
    assert other_receipt["instance_uid"] == neighbor.instance_uid

    with closing(SQLiteTaskStore(cfg.state_db_path)) as store:
        daemon._dispatch_plugin_manual_request(
            config=cfg, store=store, running=running, popens=popens, backup_running=False,
        )
        assert launched[-1] == ("plugins_apply", str(other_root))
        assert launched.count(("plugins_apply", str(root))) == 1
        assert store.get_manual_request_status(neighboring_row["id"]) == "launched"
        for proc in list(popens.values()):
            proc.wait(timeout=10)
        daemon._monitor_running(config=cfg, store=store, running=running, popens=popens)
        assert store.get_manual_request_status(neighboring_row["id"]) == "done"
    _, receipt = service.request("GET", "/api/v1/agent/receipts/plugin-neighbor", headers=headers)
    assert receipt["result"]["plugin_receipt"] == neighbor_native
    assert service.request("POST", "/api/v1/agent/operations", body=body, headers=headers)[1]["status"] == "succeeded"

    token, _ = service.credentials.issue_credential(host_uid="fixture-host", capabilities=["mautic-task"])
    with pytest.raises(APIError, match="unauthorized"):
        service.request("POST", "/api/v1/agent/operations", body=body,
                        headers={"Authorization": f"Bearer {token}"})


def test_explicit_plugin_grant_preserves_existing_registration_and_rejects_limited_credentials(monkeypatch, tmp_path):
    from mcd_agent import api

    service = MCDAPIService(_config(tmp_path))
    result = EnrollmentResult(
        "registration", "fixture-host", "fixture-agent", 5,
        "https://fixture-agent.example/api/v1/agent", "enrolled",
        "https://mcc.example", "fixture-state", "fixture-catalog",
    )
    with monkeypatch.context() as fixture:
        fixture.setattr(api, "_SUPPORTED_OPERATIONS", api._BASE_OPERATIONS)
        service.credentials.install_registration(result, "fixture-inbound")
    binding = service.credentials.registration(next_sequence=True)
    body = {"schema": "mcd-agent-plugin-access-request-v1", "host_uid": result.host_uid,
            "agent_id": result.agent_id, "generation": result.generation}
    path = "/api/v1/agent/plugin-access"
    headers = {"Authorization": "Bearer fixture-inbound"}

    with pytest.raises(APIError, match="registration_generation_mismatch"):
        service.request("POST", path, headers=headers, body={**body, "agent_id": "wrong-agent"})
    before = service.credentials.authenticate(token="fixture-inbound", host_uid=result.host_uid)
    assert set(before["capabilities"]) == api._BASE_OPERATIONS
    status, receipt = service.request("POST", path, headers=headers, body=body)
    assert status == 200
    assert receipt == {**body, "schema": "mcd-agent-plugin-access-v1", "status": "enabled",
                       "operations": sorted(api_plugin_queue.OPERATIONS),
                       "catalog_credential_sha256": hashlib.sha256(b"fixture-catalog").hexdigest()}
    assert service.request("POST", path, headers=headers, body=body) == (200, receipt)
    assert service.credentials.registration() == binding
    after = service.credentials.authenticate(token="fixture-inbound", host_uid=result.host_uid)
    assert set(after["capabilities"]) == api._BASE_OPERATIONS | api_plugin_queue.OPERATIONS
    limited, new_generation = service.credentials.issue_credential(
        host_uid=result.host_uid, capabilities=["capabilities"],
    )
    with pytest.raises(APIError, match="plugin_access_requires_registered_controller"):
        service.request("POST", path, headers={"Authorization": f"Bearer {limited}"},
                        body={**body, "generation": new_generation})


def test_existing_registration_can_accept_first_catalog_credential_without_rotation(monkeypatch, tmp_path):
    from mcd_agent import api

    service = MCDAPIService(_config(tmp_path))
    state_token, inbound_token, first_catalog_token = "s" * 64, "i" * 64, "c" * 64
    with monkeypatch.context() as fixture:
        fixture.setattr(api, "_SUPPORTED_OPERATIONS", api._BASE_OPERATIONS)
        service.credentials.install_registration(EnrollmentResult(
            "registration", "fixture-host", "fixture-agent", 5,
            "https://fixture-agent.example/api/v1/agent", "enrolled", "https://mcc.example", state_token,
        ), inbound_token)
    binding = service.credentials.registration(next_sequence=True)
    body = {"schema": "mcd-agent-plugin-access-request-v1", "host_uid": "fixture-host",
            "agent_id": "fixture-agent", "generation": 5}
    headers, path = {"Authorization": f"Bearer {inbound_token}"}, "/api/v1/agent/plugin-access"
    with pytest.raises(APIError, match="plugin_catalog_registration_unavailable"):
        service.request("POST", path, headers=headers, body=body)
    for token in (state_token, inbound_token):
        with pytest.raises(APIError, match="plugin_catalog_credential_not_distinct"):
            service.request("POST", path, headers=headers, body={**body, "catalog_credential": token})
    assert service.credentials.registration() == binding
    resp = service.request("POST", path, headers=headers, body={**body, "catalog_credential": first_catalog_token})
    assert resp[0] == 200 and resp[1]["catalog_credential_sha256"] == hashlib.sha256(first_catalog_token.encode()).hexdigest()
    assert first_catalog_token not in json.dumps(resp)
    assert service.request("POST", path, headers=headers, body={**body, "catalog_credential": "d" * 64}) == resp
    assert service.request("POST", path, headers=headers, body=body) == resp
    assert service.credentials.registration() == {**binding, "catalog_credential": first_catalog_token}


def test_durable_plugin_mutations_do_not_replay_even_with_unlimited_scheduler_retries():
    from mcd_mautic_queue_provider.ranking import _effective_task_retry_max

    config = SimpleNamespace(task_retry_max=0)
    task = SimpleNamespace(task_type="plugins_apply", manual_request_id=25)
    assert _effective_task_retry_max(config, task) == 1
