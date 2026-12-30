"""System APT provider for the registered host operation queue."""

from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
from sqlite3 import Error as SQLiteError
import re
import subprocess
import sys
import tempfile
import time

from mcd_agent import apt_jobs
from mcd_mautic_queue_provider.state import HybridTaskStore
from mcd_scheduler_core.model import COMMAND_SEPARATOR

OPERATIONS = {"apt-update": "apt_update", "apt-dist-upgrade": "apt_dist_upgrade"}
APT_GET = Path("/usr/bin/apt-get")
_OPTIONS = ("-o", "Acquire::AllowInsecureRepositories=false",
            "-o", "Acquire::AllowDowngradeToInsecureRepositories=false",
            "-o", "APT::Get::AllowUnauthenticated=false")
_UPGRADE = ("-o", "Dpkg::Options::=--force-confold", "-y", "dist-upgrade")
_UPGRADE_LINE = re.compile(r"^Inst \S+ \[[^]]+\] ", re.MULTILINE)


def available(registration) -> bool:
    return bool(registration and APT_GET.is_file() and os.access(APT_GET, os.X_OK))


def command(cfg, operation: str, operation_id: str, generation: int) -> list[str]:
    return [sys.executable, "-m", "mcd_agent.system_apt", operation, "--config", cfg.config_file_path,
            "--operation-id", apt_jobs.validate_operation_id(operation_id), "--registration-generation", str(generation)]


def enqueue(cfg, receipt, request_key: str, registration) -> None:
    if (not available(registration) or receipt["generation"] != registration["generation"]
            or receipt["host_uid"] != registration["host_uid"]):
        raise ValueError("apt_operation_unavailable")
    operation = receipt["operation"]
    with closing(HybridTaskStore(cfg.state_db_path, cfg, migrate=False)) as store:
        store.enqueue_bound_request(
            root=apt_jobs.host_task_root(cfg.state_db_path), task_type=OPERATIONS[operation], entity_id=None,
            command_str=COMMAND_SEPARATOR.join(command(cfg, operation, receipt["operation_id"], receipt["generation"])),
            timeout_sec=6 * 60 * 60, subject_id=receipt["host_uid"], request_key=request_key,
        )


def _apt(*arguments: str, capture: bool = False) -> subprocess.CompletedProcess:
    env = {**os.environ, "LC_ALL": "C", "DEBIAN_FRONTEND": "noninteractive", "NEEDRESTART_MODE": "l"}
    env.pop("APT_CONFIG", None)
    return subprocess.run([str(APT_GET), *_OPTIONS, *arguments], stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE if capture else None, text=True, env=env, check=False)


def _state_path(cfg) -> Path:
    return Path(apt_jobs.host_task_root(cfg.state_db_path)) / "apt-operation-state.json"


def recent_state(cfg, now: float) -> dict | None:
    if not getattr(cfg, "state_db_path", None):
        return None
    try:
        snapshot = json.loads(_state_path(cfg).read_text(encoding="utf-8"))
        observation = snapshot["apt_state"]
        # A failed refresh can leave stale lists. Keep that failure until an
        # explicit refresh validates the sources again.
        if observation["status"] == "error" or now - snapshot["observed_at"] < 120:
            return observation
    except (OSError, ValueError, TypeError, KeyError):
        return None
    # Keep reporting the eligible plan on installations without an MCC APT
    # observer binding, without refreshing or otherwise mutating system APT.
    if not APT_GET.is_file():
        return None
    observation = observe()
    observation["checked_at_utc"] = _utc_now()
    return observation


def _save_state(cfg, observation: dict) -> None:
    target = _state_path(cfg)
    with tempfile.NamedTemporaryFile(mode="w", dir=target.parent, delete=False, encoding="utf-8") as file:
        temporary = Path(file.name)
        try:
            json.dump({"observed_at": time.time(), "apt_state": observation}, file)
            file.flush()
            os.fsync(file.fileno())
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)


def observe() -> dict:
    plan = _apt("-s", "dist-upgrade", capture=True)
    if plan.returncode:
        return {"status": "error", "reason": "apt_plan_failed", "error_count": 1}
    # The native solver excludes holds and packages deferred by phasing.
    # An Inst without an old version is a dependency, not an installed update.
    count = len(_UPGRADE_LINE.findall(plan.stdout or ""))
    return {"status": "updates_pending" if count else "ok", "pending_regular": count,
            "pending_updates": count, "error_count": 0}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def run(cfg, operation: str) -> dict:
    result: dict = {"status": "error"}
    update = _apt("-o", "APT::Update::Error-Mode=any", "update")
    result["update_rc"] = update.returncode
    if update.returncode:
        observation = {"status": "error", "reason": "apt_update_failed", "error_count": 1}
    else:
        if operation == "apt-dist-upgrade":
            result["upgrade_rc"] = _apt(*_UPGRADE).returncode
        if result.get("upgrade_rc", 0):
            observation = {"status": "error", "reason": "apt_dist_upgrade_failed", "error_count": 1}
        else:
            observation = observe()
    observation["checked_at_utc"] = _utc_now()
    _save_state(cfg, observation)
    if observation["status"] == "error":
        result["reason"] = observation["reason"]
    else:
        result["status"] = "ok"
    return result


def result(state_db_path, operation_id: str) -> dict | None:
    stdout, _ = apt_jobs.output_paths(state_db_path, operation_id)
    machine = apt_jobs.terminal_from_output(apt_jobs.read_tail(stdout))
    if not machine or machine.get("operation_id") != operation_id:
        return None
    value = machine.get("result")
    if not isinstance(value, dict):
        return None
    return {key: value[key] for key in ("status", "update_rc", "upgrade_rc", "reason") if key in value}


def main() -> int:
    from mcd_agent.api import registration_for_state
    from mcd_agent.config import load_config
    from mcd_agent.state_push import push_state_now

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=sorted(OPERATIONS))
    parser.add_argument("--config", required=True)
    parser.add_argument("--operation-id", type=apt_jobs.validate_operation_id, required=True)
    parser.add_argument("--registration-generation", type=int, required=True)
    args = parser.parse_args()
    cfg = load_config(args.config, allow_recover_from_mcc=False)
    registration = registration_for_state(cfg.state_db_path)
    if not available(registration) or args.registration_generation != registration["generation"]:
        outcome = {"status": "error", "reason": "apt_registration_changed"}
    else:
        try:
            outcome = run(cfg, args.operation)
        except (OSError, RuntimeError, ValueError):
            outcome = {"status": "error", "reason": "apt_operation_failed"}
        try:
            # The normal state sender also retries callbacks after ACK. Publish
            # the fresh observation before making this job terminal.
            delivered, _ = push_state_now(cfg)
            if not delivered:
                logging.warning("MCD APT state was not acknowledged; the registered sender will retry")
        except (OSError, RuntimeError, ValueError, SQLiteError) as exc:
            logging.warning("MCD APT state publication failed (%s)", type(exc).__name__)
    print(apt_jobs.TERMINAL_PREFIX + json.dumps(apt_jobs.terminal_result(args.operation_id, outcome)), flush=True)
    return 0 if outcome["status"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
