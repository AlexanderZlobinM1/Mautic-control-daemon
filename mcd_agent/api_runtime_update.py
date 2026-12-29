"""Registered host runtime updates over the existing durable scheduler queue."""

from contextlib import closing
import json
import os
from pathlib import Path
import re

from mcd_agent import apt_jobs
from mcd_mautic_queue_provider.state import HybridTaskStore
from mcd_scheduler_core.model import COMMAND_SEPARATOR


OPERATION = "runtime-update"
TASK_TYPE = "mcd_runtime_update"
UPDATER = Path("/usr/bin/mcd-runtime-updater")
UPDATER_MARKER = Path("/usr/lib/mcd-runtime-updater/runtime-update-api-v1")
UNATTENDED = Path("/usr/bin/unattended-upgrade")
_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
_SHA256 = re.compile(r"[0-9a-f]{64}")


def available(cfg, registration) -> bool:
    if not registration or not registration.get("catalog_credential"):
        return False
    directory = Path(getattr(cfg, "mcd_install_dir", "/opt/mcd"))
    try:
        return (directory == Path("/opt/mcd")
                and (directory / "etc/runtime-update-owner").read_text().strip() == "apt"
                and UPDATER_MARKER.is_file()
                and all(tool.is_file() and os.access(tool, os.X_OK) for tool in (UPDATER, UNATTENDED)))
    except OSError:
        return False


def command(operation_id: str, generation: int) -> list[str]:
    return [str(UPDATER), "--operation-id", apt_jobs.validate_operation_id(operation_id),
            "--registration-generation", str(generation)]


def enqueue(cfg, receipt, request_key: str, registration) -> None:
    if (not available(cfg, registration)
            or receipt["generation"] != registration["generation"]
            or receipt["host_uid"] != registration["host_uid"]):
        raise ValueError("runtime_update_unavailable")
    with closing(HybridTaskStore(cfg.state_db_path, cfg, migrate=False)) as store:
        store.enqueue_bound_request(
            root=apt_jobs.host_task_root(cfg.state_db_path), task_type=TASK_TYPE, entity_id=None,
            command_str=COMMAND_SEPARATOR.join(command(receipt["operation_id"], receipt["generation"])),
            timeout_sec=6 * 60 * 60, subject_id=receipt["host_uid"], request_key=request_key,
        )


def result(state_db_path, operation_id: str) -> dict | None:
    stdout, _ = apt_jobs.output_paths(state_db_path, operation_id)
    for line in reversed(apt_jobs.read_tail(stdout).splitlines()):
        try:
            raw = json.loads(line)
        except ValueError:
            continue
        if not isinstance(raw, dict) or raw.get("operation_id") != operation_id:
            continue
        status = raw.get("status")
        if status not in {"updated", "up_to_date", "disabled", "deferred", "rolled_back", "failed"}:
            return None
        values = {"outcome": status}
        for key in ("previous_version", "version"):
            value = raw.get(key)
            if isinstance(value, str) and _VERSION.fullmatch(value):
                values[key] = value
        sha = raw.get("sha256")
        if isinstance(sha, str) and _SHA256.fullmatch(sha):
            values["package_sha256"] = sha
        reason = raw.get("reason")
        if isinstance(reason, str) and re.fullmatch(r"[a-zA-Z0-9_]{1,80}", reason):
            values["reason"] = reason
        if status == "updated" and not {"version", "package_sha256"} <= values.keys():
            return None
        return values
    return None
