#!/opt/mcd/venv/bin/python
"""Entrypoint for the separately versioned Advanced Permissions MCD component."""

from __future__ import annotations

import json
import re
import struct
import sys

# The installed component tree is digest-verified before each invocation.
sys.dont_write_bytecode = True

from cycle import SyncError, publish_bootstrap, reconcile_receiver, synchronize
from mcc_client import client as mcc_client
from mcd_agent.config import load_config
from mcd_agent.plugin_console_protocol import client as plugin_console_client
from mcd_agent.scenario_launcher import SCENARIO_OUTPUT_SCHEMA

_ERROR = re.compile(r"[a-z][a-z0-9_]{0,95}")


def _context() -> dict:
    header = sys.stdin.buffer.read(4)
    if len(header) != 4:
        raise SyncError("synchronization_context_invalid")
    size, = struct.unpack("!I", header)
    if not 0 < size <= 8192:
        raise SyncError("synchronization_context_invalid")
    data = sys.stdin.buffer.read(size)
    if len(data) != size or sys.stdin.buffer.read(1):
        raise SyncError("synchronization_context_invalid")
    envelope = json.loads(data)
    if not isinstance(envelope, dict) or set(envelope) not in (
        {"instance_json", "config_json"},
        {"instance_json", "config_json", "assignment_json"},
    ):
        raise SyncError("synchronization_context_invalid")
    settings = json.loads(envelope["config_json"])
    instance = json.loads(envelope["instance_json"])
    if not isinstance(settings, dict) or not isinstance(instance, dict):
        raise SyncError("synchronization_context_invalid")
    if set(settings) != {"config_file_path"} or set(instance) != {"instance_uid", "root"}:
        raise SyncError("synchronization_context_invalid")
    context = {**settings, **instance}
    if any(not isinstance(value, str) or not value for value in context.values()):
        raise SyncError("synchronization_context_invalid")
    if "assignment_json" in envelope:
        assignment = json.loads(envelope["assignment_json"])
        if (not isinstance(assignment, dict)
                or set(assignment) != {"mode", "template_id", "sha256", "bootstrap_sha256", "bootstrap_enabled"}
                or assignment["mode"] not in {"receiver", "master"}
                or assignment["bootstrap_enabled"] not in {"true", "false"}):
            raise SyncError("synchronization_context_invalid")
        context["assignment"] = assignment
    return context


def main() -> int:
    terminal = {"schema": SCENARIO_OUTPUT_SCHEMA, "frame_type": "result", "contract_version": "1.0",
                "status": "succeeded", "exit_code": 0, "completed": 1, "total": 1, "rollback": "not_needed"}
    try:
        context = _context()
        cfg = load_config(context["config_file_path"], allow_recover_from_mcc=False)
        uid, root = context["instance_uid"], context["root"]
        assignment = context.get("assignment")
        local = plugin_console_client(cfg, uid, root, command="advanced-permissions:central-sync",
                                      max_request_bytes=401_408 if assignment else 263_168)

        def plugin(payload):
            try:
                return local(payload)
            except (OSError, ValueError, TimeoutError) as exc:
                code = str(exc)
                raise SyncError(code if _ERROR.fullmatch(code) else "synchronization_local_unavailable") from exc

        mcc = mcc_client(cfg, uid, root)
        if assignment is None:
            status = synchronize(plugin, mcc)
        elif assignment["mode"] == "master":
            status = publish_bootstrap(plugin, mcc, assignment["sha256"])
        else:
            # Runtime inputs are string maps. Empty identifiers represent an
            # explicit detach or a template still awaiting its first snapshot.
            assignment = {key: value or None for key, value in assignment.items()}
            status = reconcile_receiver(plugin, mcc, assignment,
                                        bootstrap_enabled=assignment["bootstrap_enabled"] == "true")
        terminal["result"] = {"status": status}
    except (OSError, ValueError, TypeError) as exc:
        code = str(exc)
        terminal.update(status="failed", exit_code=1, completed=0, rollback="not_attempted",
                        error_code=code if _ERROR.fullmatch(code) else "synchronization_operation_failed")
    print(json.dumps(terminal), flush=True)
    return int(terminal["exit_code"])


if __name__ == "__main__":
    sys.exit(main())
