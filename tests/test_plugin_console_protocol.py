import json
from pathlib import Path
from subprocess import CompletedProcess
from types import SimpleNamespace

import pytest

from mcd_agent import plugin_console_protocol as protocol


def test_local_plugin_command_uses_bound_runtime_and_passes_json_privately(monkeypatch, tmp_path):
    root = tmp_path.resolve()
    console = root / "bin" / "console"
    console.parent.mkdir()
    console.touch()
    cfg = SimpleNamespace(php_bin="/usr/bin/php", mautic_run_as_user="fallback", state_db_path="fixture")
    install = SimpleNamespace(root=str(root), runtime="host", console_path=str(console),
                              runtime_php_bin="/usr/bin/php8.4", runtime_user="mautic-fixture")
    monkeypatch.setattr(protocol, "load_cached_install", lambda cfg, **scope: install)
    monkeypatch.setattr(protocol, "instance_maintenance_paused", lambda cfg, root: False)
    monkeypatch.setenv("MCC_STATE_CREDENTIAL", "fixture-secret-never-in-php")
    calls = []

    def bounded(self, argv, stdin, env, cwd):
        calls.append((argv, json.loads(stdin), env, cwd))
        return CompletedProcess(argv, 0, b'[2026-12-30 01:55:00] {"schema":"plugin-api-v1","status":"ok"}\n', b'ignored')

    monkeypatch.setattr(protocol.ExternalProcessPolicy, "__init__", lambda *a, **kw: None)
    monkeypatch.setattr(protocol.ExternalProcessPolicy, "_run_bounded", bounded)
    send = protocol.client(cfg, "fixture.example", str(root), command="fixture:synchronize", max_request_bytes=1024)
    payload = {"schema": "plugin-api-v1", "action": "describe"}
    assert send(payload)["status"] == "ok"
    argv, stdin, env, cwd = calls[0]
    assert argv == ["/usr/bin/sudo", "-n", "-u", "mautic-fixture", "/usr/bin/php8.4", str(console),
                    "fixture:synchronize", "--env=prod", "--no-interaction"]
    assert stdin == payload and Path(cwd) == root
    assert "MCC_STATE_CREDENTIAL" not in env
    with pytest.raises(ValueError, match="plugin_console_request_too_large"):
        send({**payload, "snapshot": "x" * 1024})
    assert len(calls) == 1
    install.root = str(root / "changed")
    with pytest.raises(ValueError, match="plugin_console_instance_binding_invalid"):
        send(payload)
    assert len(calls) == 1
