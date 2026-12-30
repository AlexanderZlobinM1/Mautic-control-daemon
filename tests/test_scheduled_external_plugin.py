from contextlib import closing
from io import BytesIO
import json
from pathlib import Path
import sys
import tarfile

import pytest

from mcd_agent import custom_scripts, daemon, scheduled_external_plugin
from mcd_agent.inventory import InstanceInventory
from mcd_agent.scenario_launcher import SCENARIO_OUTPUT_SCHEMA
from mcd_agent.time_scheduler import TimeTaskSpec, WallClockDispatcher
from test_external_component_cache import OPERATIONS, _cache_manifest, _catalog, _config, _row, _write_manifest


def test_due_installed_provider_receives_registered_instance_and_runs_once(monkeypatch, tmp_path):
    cfg = _config(tmp_path)
    cfg.state_db_path = str(tmp_path / "state.db")
    cfg.config_file_path = str(tmp_path / "mcd.toml")
    root = str(tmp_path / "registered-instance")
    with InstanceInventory(cfg.state_db_path) as inventory:
        inventory.add_or_update_manual(name="fixture", instance_uid="fixture.example", root=root,
                                       console_path=f"{root}/bin/console", local_php_path=None,
                                       mautic_major=7, db_host=None, db_port=None, db_name=None,
                                       db_user=None, db_password=None, db_table_prefix=None)
        inst, = inventory.list_instances()

    received = tmp_path / "received.json"
    terminal = {"schema": SCENARIO_OUTPUT_SCHEMA, "contract_version": "1.0", "frame_type": "result",
                "status": "succeeded", "exit_code": 0, "completed": 1, "total": 1, "rollback": "not_needed",
                "result": {"status": "ok", "details": "discard-this-output"}}
    script = (f"#!{sys.executable}\n"
              "import json, struct, sys\nfrom pathlib import Path\n"
              "length, = struct.unpack('!I', sys.stdin.buffer.read(4))\n"
              "body = json.loads(sys.stdin.buffer.read(length))\n"
              f"Path({str(received)!r}).write_text(body['plugin_runtime_json'])\n"
              f"print(json.dumps({terminal!r}))\n").encode()
    archive = BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as tar:
        entry = tarfile.TarInfo("plugin_filesystem_component/runner.py")
        entry.size = len(script)
        tar.addfile(entry, BytesIO(script))
    raw = archive.getvalue()
    row = _row("1.0.2", raw)
    _write_manifest(cfg, row, include_size=True)
    path = Path(cfg.custom_cache_dir) / "manifest.json"
    manifest = json.loads(path.read_text())
    for binding in manifest["operation_bindings"]:
        binding["runtime_input_mapping"]["plugin_runtime_json"]["fields"] = ["instance_uid", "root"]
    path.write_text(json.dumps(manifest))
    monkeypatch.setattr(custom_scripts.urllib.request, "urlopen", lambda *_a, **_kw: BytesIO(raw))
    monkeypatch.setattr(custom_scripts, "fetch_custom_manifest", lambda *_a, **_kw: _cache_manifest(cfg))
    catalog = {**_catalog(row), "descriptor": {"descriptor_schema": "mcd-external-plugin-v1"}}
    monkeypatch.setattr(custom_scripts, "fetch_external_component_catalog", lambda *_a, **_kw: catalog)
    identity = "plugin-filesystem-component"
    assert custom_scripts.external_component_preflight(cfg, identity=identity, update_plugins=True)["status"] == "ready"

    def no_fetch(*_a, **_kw):
        pytest.fail("a scheduled operation must use the installed provider")

    monkeypatch.setattr(custom_scripts, "fetch_custom_manifest", no_fetch)
    monkeypatch.setattr(custom_scripts, "fetch_external_component_catalog", no_fetch)
    operation = OPERATIONS[0]
    definition = {"runner": "external_plugin", "identity": identity, "name": operation}
    argv = daemon._scheduled_plugin_operation_args(cfg, inst, root, {}, {}, {}, definition)
    assert argv == [sys.executable, "-m", "mcd_agent.scheduled_external_plugin", "--config", cfg.config_file_path,
                    "--identity", identity, "--action", operation, "--instance-uid", "fixture.example", "--root", root]
    calls = []

    def dispatch(*_args):
        calls.append(scheduled_external_plugin.invoke(cfg, identity=identity, action=operation,
                                                      instance_uid=inst.instance_uid, root=root))
        return {"status": "launched"}

    specs = [TimeTaskSpec("fixture-provider", 60, True, dispatch)]
    with closing(daemon.TaskStore(cfg.state_db_path)) as store:
        WallClockDispatcher(store).tick(specs, now_ts=600)
        assert WallClockDispatcher(store).tick(specs, now_ts=601) == []
    assert calls == [(0, {"status": "ok"})]
    assert json.loads(received.read_text()) == {"instance_uid": inst.instance_uid, "root": root}
    assert scheduled_external_plugin.invoke(cfg, identity=identity, action=operation,
                                            instance_uid="wrong.example", root=root)[0] == 1
    assert scheduled_external_plugin.invoke(cfg, identity="absent-component", action=operation,
                                            instance_uid=inst.instance_uid, root=root)[0] == 1
    with pytest.raises(ValueError, match="scheduled_external_plugin_invalid"):
        daemon._scheduled_plugin_operation_args(cfg, inst, root, {}, {}, {}, {**definition, "args": ["--shell"]})
