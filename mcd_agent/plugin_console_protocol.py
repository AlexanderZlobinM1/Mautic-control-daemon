"""Private JSON calls to a Mautic console command declared by an installed provider."""

from __future__ import annotations

import json
import os
from pathlib import Path
import pwd
import re

from mcd_agent.commercial_self_hosted import ExternalProcessPolicy
from mcd_agent.executor import render_mautic_command
from mcd_agent.maintenance_mode import instance_maintenance_paused
from mcd_agent.mautic_local_context import load_cached_install

_COMMAND = re.compile(r"[a-z][a-z0-9-]*:[a-z][a-z0-9-]*")
_MAUTIC_TIMESTAMP = re.compile(rb"^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\] ")


def client(cfg, instance_uid: str, root: str, *, command: str, max_request_bytes: int, timeout_sec: int = 60):
    """Use the registered instance's native launcher, without inheriting agent credentials."""
    if not _COMMAND.fullmatch(command):
        raise ValueError("plugin_console_command_invalid")

    def send(payload: dict) -> dict:
        install = load_cached_install(cfg, instance_uid=instance_uid, root=root)
        project = Path(root)
        if (install.root != root or install.runtime != "host" or not project.is_absolute()
                or project == Path("/") or project.resolve() != project):
            raise ValueError("plugin_console_instance_binding_invalid")
        if instance_maintenance_paused(cfg, root):
            raise ValueError("plugin_console_instance_paused")
        php = install.runtime_php_bin or cfg.php_bin
        user = install.runtime_user or cfg.mautic_run_as_user
        if not isinstance(php, str) or not Path(php).is_absolute() or not user:
            raise ValueError("plugin_console_runtime_unavailable")
        run_as = None if user == pwd.getpwuid(os.geteuid()).pw_name else user
        argv = render_mautic_command(php_bin=php, root=root, run_as_user=run_as,
                                     console_path=install.console_path, template=command + " --env=prod")
        if argv[0] == "sudo":
            argv[:1] = ["/usr/bin/sudo", "-n"]
        raw = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
        if len(raw) > max_request_bytes:
            raise ValueError("plugin_console_request_too_large")
        policy = ExternalProcessPolicy(argv, timeout_sec=timeout_sec)
        result = policy._run_bounded(argv, raw, {"PATH": os.defpath, "LANG": "C.UTF-8"}, cwd=root)
        try:
            # Mautic applies its timestamp even to Symfony OUTPUT_RAW.
            answer = json.loads(_MAUTIC_TIMESTAMP.sub(b"", result.stdout, count=1))
        except (ValueError, UnicodeError) as exc:
            raise ValueError("plugin_console_response_invalid") from exc
        if (not isinstance(answer, dict) or answer.get("schema") != payload.get("schema")
                or (answer.get("status"), result.returncode == 0) not in {("ok", True), ("error", False)}):
            raise ValueError("plugin_console_response_invalid")
        return answer

    return send
